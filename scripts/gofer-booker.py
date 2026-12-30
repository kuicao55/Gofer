#!/usr/bin/env python3
# Vendored into Gofer: Gofer runs this copy so panel updates ship the lock logic.
# Source: maoyan-booker/booker.py (kept in sync with the compatibility fixes).
"""猫眼网页版锁票 PoC — 用 Playwright。

目标：跑通「登录态复用 → 进入影院 → 选场次 → 选座 → 停在确认锁票前」全链路。
dry-run（默认）只截图不真锁；加 --confirm 才会点"确认选座"。

⚠️ 选座/确认按钮的 DOM 选择器是按经验写的占位，实际页面 DOM 可能不同，
第一次跑成功后大概率要按浏览器开发者工具里看到的 class/ref 微调。
"""

import argparse
import itertools
import json
import re
import sys
import time
import traceback
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

# stdout 逐行 flush：被自动化（pipe）驱动时 Python 默认块缓冲，终态 marker
# 要等进程退出才 flush，外部拿不到「选好座」的即时通知。
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

from playwright.sync_api import (sync_playwright, Page, BrowserContext, Locator,
                                 TimeoutError as PlaywrightTimeoutError)

# ----------------- 常量 -----------------

USER_DATA_DIR = Path.home() / ".maoyan-booker-profile"
SCREENSHOT_DIR = Path(__file__).parent / "screenshots"
# 诊断文件目录：跟随脚本所在 runtime 目录，避免写死某个用户路径。
CACHE_DIR = Path(__file__).resolve().parent / ".cache"
MAOYAN_BASE = "https://www.maoyan.com"
MAOYAN_FILMS = f"{MAOYAN_BASE}/films"

# 登录后右上头像区会出现"我的"或用户名；未登录显示"登录"。
# 多个 fallback 避免页面改版
LOGGED_IN_SELECTORS = [
    "text=我的",                # 已登录 nav 显示"我的"
    ".user-info",              # 头像容器 class
    "[class*='userInfo']",
    "[class*='avatar']",
]
NOT_LOGGED_IN_SELECTORS = [
    "text=登录",
    "[class*='loginBtn']",
    "[class*='login-btn']",
]


# ----------------- 选座算法 -----------------

# 默认行偏好（保留为 --row-preference 的 fallback 值；正常流程 select_seats
# 会从 DOM 自动算，见 compute_row_preference()）。这个常量的顺序是按 11 排
# 影厅实测：G > H > F > J > K > I > E > D > C > B > A，含义是"中间+1 = best，
# 前后两排次优，靠后好于靠前"。
DEFAULT_ROW_PREFERENCE = "G,H,F,J,K,I,E,D,C,B,A"


class OrderUnverifiedError(RuntimeError):
    """已点击确认选座/提交订单，但没能验证到真实订单（订单号/支付倒计时/支付页）。

    用于时间范围模式防双锁：点击一旦发出就不能再"顺延到下一名"，
    同时也不能把这种未验证状态当成锁票成功（issue #13）。
    """


class SeatsTakenError(RuntimeError):
    """页面明确提示座位已被抢/不可售，订单未创建：可安全刷新选座图换下一批。

    只在点击后仍停留在选座页/订单页、且**新出现**「已被抢/已售出」等提示时抛出；
    没有明确拒绝信号时一律走 OrderUnverifiedError，绝不冒险重试（防双锁）。
    """


class Seat:
    """一个座位的描述 + Playwright Locator 句柄。"""
    __slots__ = ("row", "col", "locator", "_score")

    def __init__(self, row: str, col: int, locator: Locator):
        self.row = row          # 行字母 "A", "B", ...
        self.col = col          # 列号 1, 2, ...
        self.locator = locator  # Playwright locator（可点击）
        self._score = 0.0       # 评分（由评分阶段填入）

    def __repr__(self):
        return f"Seat({self.row}{self.col}, score={self._score:.3f})"


def row_sort_key(row: str):
    """Natural order for row IDs.

    Cinemas use either letter rows (A, B, ...) or numeric rows (1, 2, ..., 10).
    Lexicographic sorting puts "10" before "2"; numeric rows must compare as
    numbers. Mixed numeric/letter maps place numeric rows first.
    """
    text = str(row).strip()
    if text.isdigit():
        return (0, int(text))
    return (1, text)


def detect_row_labels(page: Page) -> list[str]:
    """从选座 DOM 检测所有行标签，按自然顺序排序（前→后）。

    用 .seat 而不是 .seat.selectable — sold 行也要算上，否则会漏后排或前排。
    不按字典序 sort：数字行号 1..10 会被排成 1,10,2,...，导致行偏好/中间排
    计算错误。row_sort_key 对数字行按数值、字母行按字母排序。
    """
    rows = page.evaluate(r"""() => {
        const seats = document.querySelectorAll('.seat');
        const seen = new Set();
        const out = [];
        seats.forEach(s => {
            const r = s.getAttribute('data-row-id');
            if (r && !seen.has(r)) {
                seen.add(r);
                out.push(r);
            }
        });
        return out;
    }""")
    return sorted(rows or [], key=row_sort_key)


def compute_row_preference(row_labels: list[str]) -> list[str]:
    """根据排数动态算行偏好（不再硬编码 IMAX 的 G,H,F,J,K,...）。

    规则（用户 2026-08-24 定义）：
    - Tier 1: 正中间排的后一排 = 最优 (best = middle + 1)
    - Tier 2: 正中间排本身 + best 的后一排 (即 middle 和 best+1) = 次优
    - 后续: 一层一层往外推；同层内靠后 > 靠前 ("back > front")

    这样:
    - 11 排 (A-K): G, H, F, I, E, J, D, K, C, B, A
    - 12 排 (A-L): G, H, F, I, E, J, D, K, C, L, B, A
    - 13 排 (A-M): H, I, G, J, F, K, E, L, D, M, C, B, A
    -  9 排 (A-I): F, G, E, H, D, I, C, B, A

    Args:
        row_labels: 从 DOM 检测到的所有 row-id（如 ['A','B',...,'K'] 或
                    ['1','2',...,'10']），按自然顺序（通常是前→后）

    Returns:
        按偏好从优到劣排列的 row_labels（同输入顺序，但重新排列）
    """
    n = len(row_labels)
    if n == 0:
        return []
    if n == 1:
        return list(row_labels)
    if n == 2:
        # 2 排: best = row[1]，剩下 row[0]
        return [row_labels[1], row_labels[0]]

    # 取下中位数 (lower median) — 这样奇偶排数的 "best" 都对齐到中间+1
    # N=11: middle=5 (F), best=6 (G)
    # N=12: middle=5 (F), best=6 (G)  ← 一致！
    middle = (n - 1) // 2
    best = middle + 1

    layers: list[list[int]] = [[best]]
    used: set[int] = {best}

    # Tier 2: middle, best+1
    layer = []
    if middle >= 0 and middle not in used:
        layer.append(middle)
    if best + 1 < n and (best + 1) not in used:
        layer.append(best + 1)
    if layer:
        layers.append(layer)
        used.update(layer)

    # Tier 3+: middle-(n-2), best+(n-1) 逐层外推
    layer_idx = 2  # tier 3 = 第 2 层 (0-indexed 之后)
    while True:
        back = middle - (layer_idx - 1)
        front = best + layer_idx
        layer = []
        if 0 <= back < n and back not in used:
            layer.append(back)
        if 0 <= front < n and front not in used:
            layer.append(front)
        if not layer:
            break
        layers.append(layer)
        used.update(layer)
        layer_idx += 1

    # 同层 back > front (高 index 优先)
    ranked: list[str] = []
    for layer in layers:
        for idx in sorted(layer, reverse=True):
            ranked.append(row_labels[idx])

    # 防御: 任何漏的（不应该有）
    remaining = [i for i in range(n) if i not in used]
    for idx in sorted(remaining, reverse=True):
        ranked.append(row_labels[idx])

    return ranked


def seat_score(seat: Seat, centers: dict[str, float],
               pref_rank: dict, n_rows: int) -> float:
    """综合评分 0~1：行偏好排名 × 列距离该排中心。

    用乘法而非加法的理由：
    - 加法下，最佳行 + 最差列 ≈ 次佳行 + 最佳列（互相掩盖）
    - 乘法下，两边都得高才得高分；任一边差就显著拉低
    - 这正好满足用户"非常边缘的G肯定比不上正中的I"的判断

    centers 是按排检测的中心列（见 detect_center_cols）；列号是每排独立的，
    所以不能用单一 center_col。
    """
    # 行分数：偏好排名越靠前越高分。rank 0 → 1.0，rank n-1 → 1/n
    rank = pref_rank.get(seat.row, n_rows)  # 未知行排最后
    row_score = 1.0 - (rank / max(n_rows, 1))

    # 列分数：距离该排中心列越近越高分。中心 → 1.0，边缘 → 0.0
    center_col = _center_for(centers, seat.row)
    max_dist = max(center_col - 1, 1)
    col_score = max(0.0, 1.0 - abs(seat.col - center_col) / max_dist)

    return row_score * col_score


def _center_for(centers: dict[str, float], row: str) -> float:
    """取某一排的中心列；没有该排记录时用全局兜底。"""
    return centers.get(row, centers.get("*", 18.0))


def detect_center_cols(page: Page, fallback: float | None = None) -> dict[str, float]:
    """自动检测**每一排**的中心列，而不是整张图共用一个中心列。

    猫眼的 data-column-id 是**按排编号**的：同一物理位置在不同排可能是不同的
    column-id（实测正大乐影城：x=911 处，5~11 排是 col 15.5，2~4 排是 col 18.5，
    13 排是 20.5，1 排是 6.5）。所以不存在一个全局的 center_col；用全局
    (min+max)/2 会让自动选座偏左/偏右好几列。

    这里用每一排的**几何中线**：取该排所有座位槽位（含空位）的物理中点，
    再找中轴左右最近座位的 column-id，跨过道时取平均。这样不依赖列号方向
    和列号范围是否对称。

    Args:
      fallback: 用户通过 --center-col 显式指定时，所有排都用这个值

    Returns:
      {"8": 15.5, "9": 15.5, ...} + 一个 "*" 键作为未知排的兜底。
    """
    if fallback is not None:
        return {"*": float(fallback)}

    rows = page.evaluate("""() => {
        const rows = {};
        for (const s of document.querySelectorAll('.seat[data-row-id]')) {
            const row = s.getAttribute('data-row-id');
            if (!row) continue;
            const r = s.getBoundingClientRect();
            // 跳过隐藏的重复座位图（display:none 时盒子为 0），避免把中线算歪。
            if (r.width <= 0 || r.height <= 0) continue;
            const col = parseInt(s.getAttribute('data-column-id') || '0', 10);
            const entry = rows[row] || (rows[row] = {boxes: [], seats: []});
            entry.boxes.push({l: r.left, r: r.right});
            if (col > 0) entry.seats.push({col, cx: (r.left + r.right) / 2});
        }
        const out = {};
        for (const [row, entry] of Object.entries(rows)) {
            if (!entry.seats.length || !entry.boxes.length) continue;
            const minX = Math.min(...entry.boxes.map(b => b.l));
            const maxX = Math.max(...entry.boxes.map(b => b.r));
            const midX = (minX + maxX) / 2;
            let left = null, right = null;
            for (const s of entry.seats) {
                if (s.cx <= midX && (!left || s.cx > left.cx)) left = s;
                if (s.cx >= midX && (!right || s.cx < right.cx)) right = s;
            }
            if (left && right && left.col !== right.col) {
                out[row] = (left.col + right.col) / 2;
            } else if (left || right) {
                out[row] = (left || right).col;
            }
        }
        return out;
    }""")
    centers = {str(k): float(v) for k, v in (rows or {}).items()
               if isinstance(v, (int, float))}
    if not centers:
        return {"*": 18.0}  # 兜底默认
    vals = sorted(centers.values())
    centers["*"] = vals[len(vals) // 2]
    return centers


def collect_seats(page: Page) -> list[Seat]:
    """抓页面上所有可售座位为 Seat 对象列表。"""
    raw = page.locator(".seat.selectable").all()
    seats = []
    for loc in raw:
        row = loc.get_attribute("data-row-id") or ""
        col_str = loc.get_attribute("data-column-id") or "0"
        col = int(col_str)
        if row and col > 0:
            seats.append(Seat(row=row, col=col, locator=loc))
    return seats


def _normalize_date(date_str: str | None) -> str | None:
    """把"今天"/"明天"/"后天"/"2026-08-25" 都转成 'YYYY-MM-DD'，None 原样返。

    猫眼页面里日期块显示的是 "8月24日 周日"，所以函数额外把 'YYYY-MM-DD'
    截成 'MM-DD' 用于 in-row 文本匹配。
    """
    if not date_str:
        return None
    s = date_str.strip()
    today = date.today()
    if s in ("今天", "今日"):
        d = today
    elif s in ("明天", "明日"):
        d = today + timedelta(days=1)
    elif s in ("后天", "后日"):
        d = today + timedelta(days=2)
    elif s in ("大后天",):
        d = today + timedelta(days=3)
    elif re.match(r"\d{4}-\d{2}-\d{2}", s):
        return s  # 已是标准格式
    else:
        # "X月X日" 或 "X月X号" — 本年内匹配
        m = re.match(r"(\d{1,2})月(\d{1,2})[日号]", s)
        if m:
            mm, dd = int(m.group(1)), int(m.group(2))
            d = date(today.year, mm, dd)
            # 如果日期在过去，滚到明年
            if d < today:
                d = date(today.year + 1, mm, dd)
            return d.strftime("%Y-%m-%d")
        return date_str  # 不识别就原样返回
    return d.strftime("%Y-%m-%d")


# ----------------- 工具函数 -----------------

def _trace(event: str, **fields):
    """输出结构化 trace 行（`[trace] {json}`），Gofer 会写入锁票日志 JSONL。

    只记录关键决策与耗时，供事后分析抢座/失败原因；普通日志（[lock]/[seat]）
    的 marker 规则不受影响。
    """
    rec = {"ts_ms": int(time.time() * 1000), "event": event}
    rec.update(fields)
    try:
        print("[trace] " + json.dumps(rec, ensure_ascii=False,
                                     separators=(",", ":")), flush=True)
    except Exception:
        pass


def _ms_since(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


def shot(page: Page, name: str):
    """截图到 screenshots/。包 try/except — page 被关/导航掉了不要让脚本崩。"""
    SCREENSHOT_DIR.mkdir(exist_ok=True)
    path = SCREENSHOT_DIR / f"{name}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
        print(f"[shot] {path}")
    except Exception as e:
        print(f"[shot] 截图失败（page 可能已关闭）: {e!r}")


def is_logged_in(page: Page) -> bool:
    """登录态判断：检查 Maoyan 的登录 cookie 是否存在。

    UI 元素判断太脆（avatar 可能是 div+background-image 而非 img，
    avatar 可能延迟渲染，登录浮窗可能临时隐藏登录链接）。
    用 cookie 判断最可靠：Maoyan 登录后 _m_U / _m_H cookie 必有值。
    """
    cookies = page.context.cookies("https://www.maoyan.com")
    auth_cookie_names = {"_m_U", "_m_H", "token", "uid", "_lx_s"}
    for c in cookies:
        if c["name"] in auth_cookie_names and c.get("value"):
            return True
    return False


# 美团风控 / 身份核验页特征。cookie 仍存在，但页面已被拦截，继续走只会
# 扫到 0 行场次并误报「没有可选场次」。
CHALLENGE_MARKERS = [
    "身份核验",
    "请拖动下方滑块完成拼图",
    "拖动滑块",
    "安全验证",
    "访问验证",
    "人机验证",
    "异常访问",
    "访问过于频繁",
    "验证码",
]
CHALLENGE_SELECTORS = [
    "#nc_1_wrapper",
    ".nc-container",
    ".nc_wrapper",
    "[id*='captcha']",
    "[class*='captcha']",
    "[class*='yidun']",
]


def detect_challenge(page: Page):
    """检测当前页是否为美团风控 / 身份核验页。

    命中返回可读的标记，未命中返回 None。同时检查可见文本和常见验证容器，
    避免只认标题/文案被改版绕过。
    """
    title = ""
    try:
        title = page.title()
    except Exception:
        pass
    hay = title
    try:
        hay = f"{title}\n{page.locator('body').inner_text(timeout=2000)}"
    except Exception:
        pass
    for marker in CHALLENGE_MARKERS:
        if marker in hay:
            return marker
    for sel in CHALLENGE_SELECTORS:
        try:
            if page.locator(sel).count() > 0:
                return f"选择器 {sel}"
        except Exception:
            pass
    return None


def wait_for_challenge_clear(page: Page, timeout_sec: int = 300) -> bool:
    """headed 模式下等待用户手动完成滑块 / 身份核验。"""
    deadline = time.time() + timeout_sec
    last_print = 0.0
    while time.time() < deadline:
        if detect_challenge(page) is None:
            return True
        now = time.time()
        if now - last_print > 5:
            print(f"[wait-challenge] 等待手动完成验证…剩 {int(deadline - now)}s")
            last_print = now
        time.sleep(1.5)
    return False


def _preflight_line(key: str, label: str, ok: bool, detail: str):
    """机器可读的逐项结果，Gofer 解析 `[preflight]` 前缀渲染面板。"""
    detail = " ".join((detail or "").split())
    print(f"[preflight] {'pass' if ok else 'fail'} | {key} | {label} | {detail}")


def wait_for_login(page: Page, timeout_sec: int = 300):
    """提示用户在 headed 浏览器中扫码，自动轮询登录态直到成功。

    不依赖 stdin（uv run / pipe 场景下 stdin 不可用）。
    扫码成功 → 猫眼页面刷新 → cookie 写入 → 我们检测到"登录"字样消失/头像出现。
    """
    print()
    print("=" * 60)
    print("  检测到未登录。请在弹出的浏览器窗口中扫码登录。")
    print("  脚本会自动检测登录态，登录成功后自动继续。")
    print(f"  超时 {timeout_sec}s 后仍未登录会报错退出。")
    print("=" * 60)
    deadline = time.time() + timeout_sec
    last_status_print = 0.0
    while time.time() < deadline:
        # 每 5 秒打印一次状态，避免用户以为卡住
        now = time.time()
        if now - last_status_print > 5:
            remaining = int(deadline - now)
            print(f"[wait-login] 等待中…剩 {remaining}s（请在浏览器里扫码）")
            last_status_print = now
        if is_logged_in(page):
            print("[ok] 检测到登录态，继续…")
            return
        time.sleep(1.5)
    raise RuntimeError(f"{timeout_sec}s 内未检测到登录，请重跑脚本（cookie 已持久化，下次不会再问）")


# ----------------- 预检 -----------------

def run_preflight(page: Page, args) -> bool:
    """逐项检查锁票真正的前置条件：登录态、风控页、影院页 smoke test。

    结果以 `[preflight] pass|fail | key | label | detail` 输出，Gofer 解析后
    持久化到面板。headed 模式下遇到未登录 / 风控页会等待用户手动处理。
    """
    results: list[bool] = []

    def record(key: str, label: str, ok: bool, detail: str):
        results.append(ok)
        _preflight_line(key, label, ok, detail)

    def back_to_home():
        page.goto(MAOYAN_BASE, wait_until="domcontentloaded")
        _wait_networkidle(page, timeout=5000)

    # 1) 猫眼首页可用性
    try:
        back_to_home()
        shot(page, "00_preflight_home")
        record("home", "猫眼首页", True, "已加载")
    except Exception as e:
        record("home", "猫眼首页", False, f"打开失败: {type(e).__name__}: {e}")

    # 2) 风控 / 身份核验页
    challenge = detect_challenge(page)
    if challenge and not args.headless:
        print(f"[preflight] 检测到风控页（{challenge}），请在浏览器中完成滑块/身份核验…")
        wait_for_challenge_clear(page, args.login_timeout)
        try:
            back_to_home()
        except Exception:
            pass
        challenge = detect_challenge(page)
    record(
        "challenge",
        "风控页检测",
        challenge is None,
        "未触发风控" if challenge is None else f"命中：{challenge}",
    )

    # 3) 登录态（cookie 存在 + 实际页面不是登录页）
    logged = is_logged_in(page)
    if not logged:
        if args.headless:
            record("login", "登录态", False, "cookie 缺失或已过期（headless 无法扫码）")
        else:
            print("[preflight] 未登录，请在弹出的浏览器中扫码登录…")
            try:
                wait_for_login(page, timeout_sec=args.login_timeout)
                try:
                    back_to_home()
                except Exception:
                    pass
                logged = is_logged_in(page)
                challenge = detect_challenge(page)
                ok = logged and challenge is None
                detail = (
                    "已登录"
                    if ok
                    else ("登录后被风控拦截" if challenge else "未检测到登录态")
                )
                record("login", "登录态", ok, detail)
            except Exception as e:
                record("login", "登录态", False, f"{type(e).__name__}: {e}")
    else:
        record("login", "登录态", True, "cookie 有效")

    # 4) 影院页 smoke test（可选；定时检查会降低频率）
    if args.cinema_id:
        try:
            navigate_to_cinema(page, args.cinema_id)
            ch = detect_challenge(page)
            if ch:
                record("cinema", "影院页 smoke", False, f"风控命中：{ch}")
            else:
                rows = page.locator(".show-list tr, .show-list li, table tr").count()
                record(
                    "cinema",
                    "影院页 smoke",
                    rows > 0,
                    f"扫到 {rows} 行场次" if rows > 0 else "未扫到场次",
                )
        except Exception as e:
            record(
                "cinema",
                "影院页 smoke",
                False,
                f"{type(e).__name__}: {e}",
            )
    else:
        record("cinema", "影院页 smoke", True, "未提供测试影院，已跳过")

    ok = all(results)
    print(
        f"[preflight] summary | {'ok' if ok else 'fail'} | "
        f"{sum(results)}/{len(results)} checks passed"
    )
    return ok


# ----------------- 主流程 -----------------

def _wait_networkidle(page: Page, timeout: int = 5000) -> bool:
    """等待 networkidle，但把超时当成「页面可能已可用」而不是致命错误。

    猫眼页面有持续的广告/统计/长连接请求，networkidle 偶发不触发（issue #3）。
    是否真的可用交给后续的具体 selector / locator 判断，避免一次抖动让整次
    锁票直接失败。返回是否在超时前进入 networkidle。
    """
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
        return True
    except PlaywrightTimeoutError:
        print(f"[warn] networkidle {timeout}ms 未触发，页面可能已可用，继续")
        return False


def navigate_to_cinema(page: Page, cinema_id: str):
    """打开影院页。等电影列表加载。"""
    url = f"{MAOYAN_BASE}/cinema/{cinema_id}"
    print(f"[nav] cinema: {url}")
    page.goto(url, wait_until="domcontentloaded")
    _wait_networkidle(page, timeout=5000)
    # 真实内容信号：影院页的电影列表 / 场次表。networkidle 不是可用性的前置条件，
    # 但内容 selector 是；15s 内没出现也继续，由 click_movie / click_showtime
    # 各自的 selector 给出更具体的错误。
    try:
        page.wait_for_selector(".movie-list, .show-list, tr", timeout=15000,
                               state="attached")
    except PlaywrightTimeoutError:
        print("[warn] 影院页内容 selector 15s 内未出现，继续（后续步骤会再判断）")
    # 关掉首页/影院页一进就弹的"扫码下载APP"浮窗（modal），否则后面 click_movie
    # 会误匹配 modal 里隐藏的'直接选座购票'链接（not visible → TimeoutError）
    close_app_promo_modal(page)
    shot(page, "01_cinema")


def close_xseats_notice_modal(page: Page, max_attempts: int = 3):
    """关掉 xseats 选座页的"提示性"弹窗。

    已知两类（视场次距离今天的天数触发）：
    A. "您选的是周四 8月27日的场次" → 按钮"我知道了"
    B. "请在 X 分钟内完成支付" → 倒计时提示，可能没有按钮

    策略（按优先级尝试）：
    1. JS 全文搜索 — 找包含"我知道了"文本的元素（跨 tag/role），
       可能是 <button> / <a> / <span> / <div role="button"> / <p>
    2. 找 modal 内的 X / × 关闭按钮
    3. 兜底调用 close_app_promo_modal

    因为这个 modal 不一定每次都出现，每次进 xseats 都调一次是安全的 —
    没 modal 时早返回（O(1) 选择器检查）。
    """
    for attempt in range(max_attempts):
        # 1) JS 直接搜"我知道了"文本 — 不依赖 tag/role/class
        clicked = False
        try:
            clicked = page.evaluate(r"""() => {
                const wantTexts = ['我知道了', '知道了', '我知'];
                const all = Array.from(document.querySelectorAll('*'));
                for (const el of all) {
                    // 只看叶子或近似叶子节点（少子节点）— 避免匹配到外层 <div>
                    if (el.children.length > 3) continue;
                    const txt = (el.innerText || el.textContent || '').trim();
                    if (!txt) continue;
                    // 文本必须精确（去掉空白后）匹配 wantTexts 之一
                    const compact = txt.replace(/\s+/g, '');
                    if (!wantTexts.includes(compact)) continue;
                    // 可见
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    // 不能是已 disabled 的元素
                    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                    // 点击 — 使用事件派发，绕过 pointer intercept 警告
                    el.scrollIntoView({block: 'center'});
                    el.click();
                    return {
                        tag: el.tagName.toLowerCase(),
                        cls: String(el.className || '').slice(0, 60),
                        txt: compact,
                    };
                }
                return null;
            }""")
        except Exception as e:
            print(f"[notice-modal] JS 搜索失败: {e!r}")

        if clicked:
            print(f"[notice-modal] 已点击 <{clicked['tag']} class='{clicked['cls']}'> "
                  f"text='{clicked['txt']}' (attempt {attempt + 1})")
            time.sleep(0.4)
            continue  # 可能还有第二个 modal

        # 2) 找 modal 内的关闭按钮（X / ×）
        try:
            x_btn = page.locator(
                "div[class*='modal']:visible >> "
                "[class*='close' i]:visible, "
                "[aria-label='close']:visible, "
                "button:has-text('×'), button:has-text('✕')"
            ).first
            if x_btn.count() > 0 and x_btn.is_visible(timeout=500):
                x_btn.click(timeout=2000)
                print(f"[notice-modal] 已点击 X (attempt {attempt + 1})")
                time.sleep(0.4)
                continue
        except Exception:
            pass

        # 3) 没有可点的提示 modal — 退出循环
        break

    # 兜底
    close_app_promo_modal(page)


def close_app_promo_modal(page: Page):
    """关掉"扫码下载APP购票更优惠"浮窗（如果还在）。

    猫眼很多页加载后会立刻弹这个 modal，里面已经放了第一个场次的'直接选座购票'链接。
    这个链接放在 DOM 里（hidden），被 :has-text / href 选择器匹配后 Playwright 等不到 visible
    就 30s 超时。所以要在任何 click 之前关掉。

    关闭策略（按优先级尝试）：
    1. modal 内的 close 按钮 (X / 关闭 / 跳过)
    2. 点击 modal 外部（backdrop）
    3. ESC 键
    """
    modal = page.locator(
        "[class*='modal']:visible, [class*='Modal']:visible, "
        "[class*='popup']:visible, [class*='Popup']:visible, "
        "[role='dialog']:visible, [class*='app-promo']:visible, "
        "[class*='downloadDialog']:visible"
    ).first
    if modal.count() == 0:
        return

    # 1. 找 modal 内的关闭按钮
    close_candidates = [
        "button:has-text('关闭')",
        "button:has-text('跳过')",
        "button:has-text('取消')",
        "a:has-text('关闭')",
        "a:has-text('跳过')",
        "[class*='close']:visible",
        "[class*='Close']:visible",
        "[aria-label='close']:visible",
        "[aria-label='Close']:visible",
        # X 文字符号（极少数猫眼版本用纯字符）
        "button:has-text('×')",
        "button:has-text('✕')",
    ]
    for sel in close_candidates:
        loc = modal.locator(sel).first
        if loc.count() > 0:
            try:
                loc.click(timeout=2000)
                print(f"[modal] 已关闭: {sel}")
                time.sleep(0.3)
                return
            except Exception:
                continue

    # 2. 点 backdrop（modal 外面的遮罩）
    backdrop = page.locator(
        "[class*='mask']:visible, [class*='Mask']:visible, "
        "[class*='overlay']:visible, [class*='Overlay']:visible"
    ).first
    if backdrop.count() > 0:
        try:
            backdrop.click(position={"x": 5, "y": 5}, timeout=2000)
            print("[modal] 已点击 backdrop 关闭")
            time.sleep(0.3)
            return
        except Exception:
            pass

    # 3. ESC
    try:
        page.keyboard.press("Escape")
        print("[modal] 已按 ESC")
        time.sleep(0.3)
    except Exception:
        pass


def click_movie(page: Page, movie_id: str):
    """点开指定电影。等场次列表加载。"""
    # 经验：电影卡片有 data 属性；找不到时尝试文本匹配。
    print(f"[nav] click movie {movie_id}")
    # 占位选择器 — 按实际 DOM 调整
    candidates = [
        f"[data-movie-id='{movie_id}']",
        f"[data-id='{movie_id}']",
        f"a[href*='/film/{movie_id}']",
        # 猫眼影院页电影卡片的常见入口
        f"a[href*='/films/{movie_id}']",
        f"a[href*='movieId={movie_id}']",
    ]

    def _is_in_modal_or_hidden(el) -> bool:
        """判断元素是不是藏在 modal 里 / 被遮罩盖着。返回 True 跳过。"""
        try:
            visible = el.is_visible(timeout=300)
            in_modal = el.evaluate(
                "el => !!el.closest("
                "  \"[class*='modal' i],[class*='Modal'],[class*='popup' i],[class*='Popup'],[role='dialog']\""
                ")"
            )
            return (not visible) or in_modal
        except Exception:
            return True  # 检查失败也算"不可点"

    clicked = False
    for sel in candidates:
        loc = page.locator(sel)
        n = loc.count()
        for i in range(n):
            el = loc.nth(i)
            if _is_in_modal_or_hidden(el):
                continue
            try:
                el.click(timeout=5000)
                clicked = True
                print(f"[nav] 电影卡片 selector 命中: {sel} (idx={i})")
                break
            except Exception:
                continue
        if clicked:
            break
    if not clicked:
        # 兜底：扫一下页面上所有 a[href*=film]，把电影 ID 列表打出来
        try:
            candidates_a = page.evaluate("""() => {
                const out = [];
                document.querySelectorAll('a[href*="/film"]').forEach(a => {
                    const m = a.getAttribute('href').match(/film[s]?\\/(\\d+)/);
                    if (m) out.push({id: m[1], text: (a.innerText||'').trim().slice(0,40)});
                });
                return out.slice(0, 10);
            }""")
            avail = ", ".join(f"{x['id']}({x['text']})" for x in candidates_a) or "(无 /film/ 链接)"
        except Exception as ex:
            avail = f"(扫失败: {ex})"
        raise RuntimeError(
            f"找不到电影 {movie_id} 的入口。"
            f"页面上扫到的 film 链接: {avail}"
            f" 截图 {SCREENSHOT_DIR}/01_cinema.png")
    _wait_networkidle(page, timeout=5000)
    shot(page, "02_movie")


def _click_date_tab(page: Page, ymd: str):
    """点日期 tab — 让 cinema 页面的"高速票"表格切到指定日期。

    ymd: 'YYYY-MM-DD'

    Maoyan 实际格式（从 DOM 抓到的）：
        <span class="date-item active" data-index="0">今天 8月24</span>
        <span class="date-item" data-index="1">明天 8月25</span>
        <span class="date-item" data-index="2">后天 8月26</span>
        <span class="date-item" data-index="3">周四 8月27</span>
        <span class="date-item" data-index="4">周五 8月28</span>

    关键：data-index 就是今天起算的天数（0=今天, 1=明天, ...）。
    直接按 data-index 拿最可靠。

    策略按优先级：
    1. JS: [data-index="N"] where N = delta_days from today
    2. 文本匹配（含"X月X"和"X月X日"两种格式）
    3. 全部失败时打印 [data-index] 所有 tab 供诊断
    """
    y, m, d = ymd.split("-")
    y_int, m_int, d_int = int(y), int(m), int(d)
    today = date.today()
    delta_days = (date(y_int, m_int, d_int) - today).days

    close_app_promo_modal(page)

    # 1) 最靠谱：data-index
    if delta_days >= 0:
        sel_idx = f'span.date-item[data-index="{delta_days}"]'
        loc = page.locator(sel_idx).first
        if loc.count() > 0:
            try:
                loc.scroll_into_view_if_needed(timeout=1500)
                loc.click(timeout=2000)
                print(f"[date-tab] data-index={delta_days} 命中 ({sel_idx})")
                time.sleep(0.6)
                return
            except Exception as e:
                print(f"[date-tab] data-index={delta_days} click 失败: {e!r}")

    # 2) 文本匹配：Maoyan 文本可能是 "今天 8月24" 或 "周四 8月27" — 注意没"日"字
    text_alt = f"{m_int}月{d_int}"  # "8月27"（无"日"）
    text_alt_full = f"{m_int}月{d_int}日"  # "8月27日"（兜底）
    for text in [text_alt, text_alt_full]:
        for sel in [
            f"span.date-item:has-text('{text}')",
            f"text={text}",
            f"[class*='date' i]:has-text('{text}')",
            f"li:has-text('{text}')",
            f"a:has-text('{text}')",
            f"span:has-text('{text}')",
            f"div:has-text('{text}')",
        ]:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=300):
                try:
                    loc.scroll_into_view_if_needed(timeout=1500)
                    loc.click(timeout=2000)
                    print(f"[date-tab] 文本命中: '{text}' via {sel}")
                    time.sleep(0.6)
                    return
                except Exception:
                    continue

    # 3) 全部失败 — 打印所有 [data-index] tab 帮助诊断
    print(f"[date-tab] 没找到 {ymd} 对应的 tab，可用的 date-item:")
    try:
        tabs = page.evaluate(r"""() => {
            return Array.from(document.querySelectorAll('[data-index]')).map(el => ({
                idx: el.getAttribute('data-index'),
                text: (el.innerText || el.textContent || '').trim().slice(0, 30),
                tag: el.tagName.toLowerCase(),
                cls: String(el.className || '').slice(0, 60),
            }));
        }""")
        seen = set()
        for t in tabs:
            key = (t['idx'], t['text'])
            if key in seen:
                continue
            seen.add(key)
            print(f"  data-index={t['idx']} <{t['tag']} class='{t['cls']}'>{t['text']!r}")
    except Exception as e:
        print(f"  (列 tab 失败: {e!r})")
    print("[date-tab] 兜底：继续用当前 tab（多半是今天）的场次")


def _dump_available_showtimes(page: Page) -> list[dict]:
    """扫描页面上所有场次行 — 兜底用（诊断级）。

    同时执行：
    1. 按 '购票' 按钮回溯查行 — 找得到场次时直接返回
    2. 把整个 <body> innerHTML dump 到 .cache/page.html 便于用户/我检查 DOM
    3. 抓所有 'xseats' 链接，作为旁路

    之前 dump 返回 [] 的原因有三个常见：(a) click 后表格还没渲染完；
    (b) 按钮在屏幕外 / opacity:0；(c) modal 把按钮挡了。此版本把它们都点出来。
    """
    # 让任何异步 render 跑完再 dump
    _wait_networkidle(page, timeout=5000)
    time.sleep(0.8)

    # 1) dump 整页 HTML，便于本地检查
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        html_path = CACHE_DIR / "page.html"
        html_path.write_text(page.content(), encoding="utf-8")
        print(f"[dump] 页面 HTML 已存到 {html_path}")
    except Exception as e:
        print(f"[dump] 存 HTML 失败: {e}")

    # 2) 主 dump：找购票按钮 + 回溯行
    try:
        result = page.evaluate(r"""() => {
            const out = [];
            const seen = new Set();
            const buyKeywords = ['选座购票', '购票', '立即预订', '选座', '立即购买', '订票'];

            // 抓所有可能是按钮的元素
            const cands = document.querySelectorAll('a, button, [class*="btn" i]');
            const btns = [];
            cands.forEach(el => {
                const t = (el.innerText || el.textContent || '').trim();
                if (!t) return;
                if (buyKeywords.some(k => t.includes(k))) {
                    btns.push({el, text: t.slice(0, 20)});
                }
            });

            for (const {el: btn, text} of btns) {
                // 跳过 modal 里的按钮
                if (btn.closest('[class*="modal" i],[class*="popup" i],[role="dialog"]')) {
                    out.push({_skip: 'modal', text, tag: btn.tagName.toLowerCase()});
                    continue;
                }
                // 跳过不可见的按钮
                const rect = btn.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) {
                    out.push({_skip: 'invisible', text, tag: btn.tagName.toLowerCase()});
                    continue;
                }
                // 回溯到行
                const row = btn.closest(
                    'tr, li, ul > li, [class*="row" i], [class*="item" i], [class*="cell" i]'
                ) || btn.parentElement;
                const rowText = (row.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 200);
                const t = rowText.match(/(\d{1,2}:\d{2})/);
                const p = rowText.match(/[¥￥]\s*(\d+(?:\.\d+)?)/);
                const a = btn.closest('a') || (btn.tagName === 'A' ? btn : null);
                const href = a ? (a.href || '') : '';
                if (seen.has(rowText + href)) continue;
                seen.add(rowText + href);
                out.push({
                    text: rowText,
                    time: t ? t[1] : '',
                    price: p ? p[1] : '',
                    href,
                    btnText: text,
                });
            }

            // 旁路：抓 xseats 链接，看哪条路直连选座页
            const xseats = [];
            document.querySelectorAll('a[href*="/xseats/"]').forEach(a => {
                xseats.push({href: a.href, text: (a.innerText||'').trim().slice(0,20)});
            });
            return {rows: out, xseats: xseats.slice(0, 10)};
        }""")
    except Exception as e:
        return [{"_error": str(e)}]

    # 把 xseats 旁路结果也返回出去 — 给 click_showtime 备用
    if isinstance(result, dict):
        return result.get("rows", []) + [
            {"_xseats": True, **x} for x in result.get("xseats", [])
        ]
    return result if isinstance(result, list) else []


def _find_xseats_url_for_showtime(page: Page, target_time: str,
                                   target_date_norm: str | None,
                                   movie_id: str | None) -> str | None:
    """直接找场次 row 对应的 xseats URL — 绕过整个 modal dance。

    Maoyan cinema 页每个 <tr class="..."> 的最后一个 <td> 里有：
      <div class="modal-mask">
        ...
        <a href="/xseats/{id}?movieId=...&cinemaId=..." class="modal-buy-btn">直接选座购票</a>
      </div>
      <span class="buy-btn normal" data-act="show-click">选座购票</span>

    既然 row 内部藏着 xseats URL，我们直接读出来，比触发 modal + 点"直接选座购票"稳得多。

    ⚠️ 注意：cinema 页可能同时有多个电影+多个日期的 rows，其中只有 1 个电影+1 个日期
    的 table 是可见的（display:block），其它的 display:none。这里不能用 visible 来过滤 —
    否则只看见活跃电影。全部 row 都查，按 movieId + URL 日期精确挑。

    0 匹配时也要打诊断（之前太安静了，看不出为啥）。

    Args:
      target_time: '22:55'
      target_date_norm: 'YYYY-MM-DD' 或 None
      movie_id: 过滤用

    Returns:
      完整 xseats URL 或 None
    """
    # ⭐ 时间规范化：'9:45' -> '09:45'，'13:00' -> '13:00'
    # Maoyan DOM 里 begin-time 永远是 HH:MM 两位，但用户可能传 '9:45'
    def _norm_time(t: str) -> str:
        t = (t or "").strip()
        m = re.match(r"^(\d{1,2}):(\d{1,2})$", t)
        if not m:
            return t
        return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"

    target_time_norm = _norm_time(target_time)
    print(f"[find-xseats] 开始: target={target_time!r} "
          f"normalized={target_time_norm!r} "
          f"movieId={movie_id or '*'} "
          f"date={target_date_norm or '*'}")

    try:
        result = page.evaluate(r"""({targetTime, targetDate, movieId}) => {
            // 内部把两边都规整成 HH:MM 再比 — 处理 '9:45' vs '09:45'
            function normTime(s) {
                const m = String(s || '').trim().match(/^(\d{1,2}):(\d{2})$/);
                if (!m) return '';
                return (parseInt(m[1], 10).toString().padStart(2, '0') + ':' + m[2]);
            }
            const targetNorm = normTime(targetTime);
            const timeRe = new RegExp('^\\s*' + targetNorm + '\\s*$');
            const rows = Array.from(document.querySelectorAll('tr'));
            const out = [];
            const all_with_time = []; // 不带过滤的 — 0 匹配时做诊断
            for (const row of rows) {
                const beginTimeEl = row.querySelector('span.begin-time');
                if (!beginTimeEl) continue;
                const rowTime = (beginTimeEl.innerText || beginTimeEl.textContent || '').trim();
                if (!rowTime.match(/\d{1,2}:\d{2}/)) continue;

                const a = row.querySelector('div.modal-mask a[href*="/xseats/"]');
                if (!a) continue;
                let href = a.getAttribute('href') || '';
                if (href.startsWith('/')) href = location.origin + href;
                const mId = (href.match(/movieId=(\d+)/) || [])[1] || '';
                const urlYmd = (href.match(/xseats\/(\d{8})/) || [])[1] || '';

                const rect = row.getBoundingClientRect();
                const visible = rect.width > 0 && rect.height > 0;

                all_with_time.push({
                    time: rowTime, movieId: mId, urlYmd, visible,
                    href: href.slice(0, 90),
                });

                if (!timeRe.test(rowTime)) continue;
                if (movieId && mId !== movieId) continue;

                out.push({
                    time: rowTime, href, visible,
                    urlYmd, dateText: '',
                });
            }
            return {matched: out, all_with_time, targetNorm};
        }""", {"targetTime": target_time, "targetDate": target_date_norm or "",
               "movieId": movie_id or ""})
    except Exception as e:
        print(f"[find-xseats] JS 错误: {e}")
        return None

    # JS 现在返回 dict {matched, all_with_time}
    if isinstance(result, dict):
        matched = result.get("matched") or []
        all_with_time = result.get("all_with_time") or []
    else:
        matched = result or []
        all_with_time = []

    # ⭐ 关键修复：0 匹配时也要打印诊断 — 之前太安静
    print(f"[find-xseats] target={target_time!r} movieId={movie_id or '*'} "
          f"date={target_date_norm or '*'}: matched={len(matched)} "
          f"total_rows_with_time={len(all_with_time)}")

    if matched:
        for r in matched:
            print(f"  ✓ time={r.get('time')} urlYmd={r.get('urlYmd')} "
                  f"visible={r.get('visible')} "
                  f"href={r.get('href', '')[:90]}")
    elif all_with_time:
        # 显示全部 begin-time 行的诊断
        from collections import Counter
        time_counter = Counter(r['time'] for r in all_with_time)
        movie_counter = Counter(r['movieId'] for r in all_with_time
                                if r['time'] == target_time or True)
        print(f"[find-xseats] 0 匹配。看页面上有什么：")
        print(f"  全部时间分布: {dict(time_counter)}")
        print(f"  {target_time} 行的 movieId 分布:")
        for r in all_with_time:
            if r['time'] == target_time:
                print(f"    movieId={r['movieId']} urlYmd={r['urlYmd']} "
                      f"visible={r['visible']}")

    if not matched:
        return None

    # 匹配后按 urlYmd 过滤目标日期；不要窜到错日期
    if target_date_norm:
        target_ymd = target_date_norm.replace("-", "")
        dated = [r for r in matched if r.get("urlYmd") == target_ymd]
        if dated:
            return dated[0]["href"]
        print(f"[find-xseats] 没有 urlYmd={target_ymd} 的 row，候选: "
              f"{sorted(set(r['urlYmd'] for r in matched))}")
        return None

    return matched[0]["href"]


def _find_nearest_xseats_url(page: Page, target_time: str,
                             target_date_norm: str | None,
                             movie_id: str | None,
                             tolerance_min: int = 60
                             ) -> tuple[str | None, dict | None]:
    """目标时间无场次时，找 ±tolerance_min 分钟内最近的场次。

    Returns:
      (url, info) — url 非空就跳；info['candidates'] 是全部候选（用于诊断）
      都 None 表示 JS 出错或无候选
    """
    try:
        candidates = page.evaluate(r"""({targetTime, targetDate, movieId, tolMin}) => {
            function timeToMin(s) {
                const m = String(s || '').trim().match(/^(\d{1,2}):(\d{2})$/);
                if (!m) return null;
                return parseInt(m[1], 10) * 60 + parseInt(m[2], 10);
            }
            const targetMin = timeToMin(targetTime);
            const targetYmd = (targetDate || '').replace(/-/g, '');
            const rows = Array.from(document.querySelectorAll('tr'));
            const out = [];
            for (const row of rows) {
                const beginTimeEl = row.querySelector('span.begin-time');
                if (!beginTimeEl) continue;
                const rowTime = (beginTimeEl.innerText || beginTimeEl.textContent || '').trim();
                const rowMin = timeToMin(rowTime);
                if (rowMin === null) continue;

                const a = row.querySelector('div.modal-mask a[href*="/xseats/"]');
                if (!a) continue;
                let href = a.getAttribute('href') || '';
                if (href.startsWith('/')) href = location.origin + href;
                const mId = (href.match(/movieId=(\d+)/) || [])[1] || '';
                const urlYmd = (href.match(/xseats\/(\d{8})/) || [])[1] || '';

                // 过滤：同电影 + 同日期（targetDate 给定的情况下）
                if (movieId && mId !== movieId) continue;
                if (targetYmd && urlYmd !== targetYmd) continue;

                const dist = Math.abs(rowMin - targetMin);
                out.push({
                    time: rowTime,
                    distance: dist,
                    href,
                    movieId: mId,
                    urlYmd,
                });
            }
            // 距离小优先；相同距离下选稍晚的（更接近"下一场"）
            out.sort((a, b) => (a.distance - b.distance) || (-1));
            return {targetMin, candidates: out, toleranceMin: tolMin};
        }""", {"targetTime": target_time,
               "targetDate": target_date_norm or "",
               "movieId": movie_id or "",
               "tolMin": tolerance_min})
    except Exception as e:
        print(f"[find-nearest] JS 错误: {e!r}")
        return None, None

    target_min = candidates.get("targetMin") if isinstance(candidates, dict) else None
    cands = candidates.get("candidates", []) if isinstance(candidates, dict) else []
    tol = candidates.get("toleranceMin", tolerance_min) if isinstance(candidates, dict) else tolerance_min

    print(f"[find-nearest] target={target_time!r} ({target_min}min) "
          f"movieId={movie_id or '*'} date={target_date_norm or '*'} "
          f"tolerance=±{tol}min: 候选 {len(cands)} 个")

    if not cands:
        return None, {"candidates": [], "tolerance_min": tol, "reason": "no_rows"}

    best = cands[0]
    if best["distance"] > tol:
        # 超出容差 — 列全部可用场次给用户看
        available = sorted({c['time'] for c in cands})
        print(f"[find-nearest] 最近 {best['time']} (距 {best['distance']}min) "
              f"也超出 ±{tol}min 容差")
        print(f"[find-nearest] {target_date_norm or '该日期'} "
              f"{movie_id or '任意电影'} 的可用场次: {available}")
        return None, {"candidates": cands, "tolerance_min": tol,
                      "available_times": available, "reason": "out_of_tolerance"}

    # 在容差内 — 打印决策
    print(f"[find-nearest] 目标 {target_time} 无场次，"
          f"就近选 {best['time']} (距离 {best['distance']}min, "
          f"urlYmd={best['urlYmd']}, movieId={best['movieId']})")
    return best["href"], best


def _parse_time_range(s: str) -> tuple[int, int]:
    """解析 '15:00-19:00' → (start_min, end_min) 当日分钟数。

    hour 归一化为两位（DOM 里 begin-time 永远是 HH:MM，用户可能传 H:MM，
    见 README 踩坑记录 #1）。跨天范围（end <= start）不支持。
    """
    if not s:
        raise ValueError("--show-time-range 不能为空")
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$", s)
    if not m:
        raise ValueError(
            f"--show-time-range 格式应为 'HH:MM-HH:MM'（如 '15:00-19:00'），"
            f"收到: {s!r}")
    sh, sm, eh, em = (int(g) for g in m.groups())
    if sh > 23 or sm > 59 or eh > 23 or em > 59:
        raise ValueError(f"--show-time-range 时间非法: {s!r}")
    start, end = sh * 60 + sm, eh * 60 + em
    if end <= start:
        raise ValueError(
            f"--show-time-range 结束时间必须晚于开始（不支持跨天）: {s!r}")
    return start, end


def _find_sessions_in_range(page: Page, start_min: int, end_min: int,
                            target_date_norm: str | None,
                            movie_id: str | None) -> tuple[list[dict], list[dict]]:
    """找目标日期内、时间落在 [start_min, end_min] 区间里的全部场次。

    扫描模式仿 _find_nearest_xseats_url：遍历 <tr> 读 span.begin-time +
    div.modal-mask a[href*=/xseats/]，按 movieId + urlYmd 过滤后，再按
    行分钟是否落在范围内过滤（两者统一按 HH:MM 归一化）。

    Returns:
      (sessions, all_rows)
      sessions: [{time, minutes, url, price, movieId, urlYmd}] 按时间升序
      all_rows: 过滤前扫描到的所有行（诊断用）
    """
    try:
        result = page.evaluate(r"""({startMin, endMin, targetDate, movieId}) => {
            function toMin(s) {
                const m = String(s || '').trim().match(/^(\d{1,2}):(\d{2})$/);
                if (!m) return null;
                return parseInt(m[1], 10) * 60 + parseInt(m[2], 10);
            }
            const targetYmd = (targetDate || '').replace(/-/g, '');
            const rows = Array.from(document.querySelectorAll('tr'));
            const all = [];
            const matched = [];
            for (const row of rows) {
                const beginEl = row.querySelector('span.begin-time');
                if (!beginEl) continue;
                const rowTime = (beginEl.innerText || beginEl.textContent || '').trim();
                const minutes = toMin(rowTime);
                if (minutes === null) continue;

                const a = row.querySelector('div.modal-mask a[href*="/xseats/"]');
                if (!a) continue;
                let href = a.getAttribute('href') || '';
                if (href.startsWith('/')) href = location.origin + href;
                const mId = (href.match(/movieId=(\d+)/) || [])[1] || '';
                const urlYmd = (href.match(/xseats\/(\d{8})/) || [])[1] || '';
                const priceM = (row.innerText || '').match(/[¥￥]\s*(\d+(?:\.\d+)?)/);
                // 厅类型：<span class="hall">IMAX 激光厅</span>（lang 是语言，别混）
                const hallEl = row.querySelector('span.hall');
                const hall = hallEl
                    ? (hallEl.innerText || hallEl.textContent || '').trim()
                    : '';

                const rec = {
                    time: rowTime, minutes, url: href,
                    price: priceM ? priceM[1] : '',
                    movieId: mId, urlYmd,
                    hall,
                    imax: /imax/i.test(hall),
                };
                all.push(rec);
                if (movieId && mId !== movieId) continue;
                if (targetYmd && urlYmd !== targetYmd) continue;
                if (minutes < startMin || minutes > endMin) continue;
                matched.push(rec);
            }
            matched.sort((a, b) => a.minutes - b.minutes);
            return {matched, all};
        }""", {"startMin": start_min, "endMin": end_min,
               "targetDate": target_date_norm or "",
               "movieId": movie_id or ""})
    except Exception as e:
        print(f"[range] 范围枚举 JS 错误: {e!r}")
        return [], []

    if isinstance(result, dict):
        matched = result.get("matched") or []
        all_rows = result.get("all") or []
    else:
        matched, all_rows = result or [], []
    print(f"[range] {target_date_norm or '(当前日期)'} "
          f"{movie_id or '全部电影'} 区间内命中 {len(matched)} 场 "
          f"(扫描到 {len(all_rows)} 行)")
    return matched, all_rows


def _filter_zone_seats(seats: list[Seat], row_preference: list[str],
                        centers: dict[str, float]) -> list[Seat]:
    """最佳位置区域 = 偏好前 3 排（最佳排+前后次佳排） × 该排中心列 ±3。

    列号按排独立编号，所以每一排要用自己的中心列判断，不能共用全局范围。
    """
    zone_rows = set(row_preference[:3])
    zseats = []
    for s in seats:
        if s.row not in zone_rows:
            continue
        center = _center_for(centers, s.row)
        lo, hi = int(center) - 3, int(center) + 3
        if lo <= s.col <= hi:
            zseats.append(s)
    return zseats


def _best_batch_in_zone(seats: list[Seat], num_seats: int,
                        force_consecutive: bool,
                        row_preference: list[str],
                        centers: dict[str, float]) -> list[Seat]:
    """最佳位置区域内凑 num_seats 张（连坐/独立）的最优批次。"""
    zseats = _filter_zone_seats(seats, row_preference, centers)
    if force_consecutive:
        return _select_consecutive(zseats, num_seats, row_preference)
    return _select_individual(zseats, num_seats)


def _evaluate_session(page: Page, session: dict,
                      num_seats: int, force_consecutive: bool,
                      row_preference: list[str] | None,
                      center_col: float | None,
                      auto_row_preference: bool) -> dict:
    """加载一个场次的选座图，只读评估其最优座位批次质量。

    只读不点（locator 绑当前页，评估完就 goto 走人，不产生点击副作用）。
    返回 dict：
      成功: {time, url, price, batch: [(row,col),...], avg_score, top_score}
      失败: {time, url, price, reason}
    """
    time_str = session["time"]
    url = session["url"]
    started = time.perf_counter()
    print(f"\n[range-eval] 评估 {time_str} … ({url[:70]})")
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            page.goto(url, wait_until="domcontentloaded")
            _wait_networkidle(page, timeout=5000)
            wait_seat_map(page)  # 内含 close_xseats_notice_modal
            close_xseats_notice_modal(page)
            last_err = None
            break
        except Exception as e:
            last_err = e
            if attempt == 0:
                print(f"[range-eval] {time_str} 选座页加载失败，重试一次: {e!r}")
    if last_err is not None:
        reason = f"选座页加载失败: {last_err!r}"
        _trace("session_eval", time=time_str, ok=False, reason=reason,
               elapsed_ms=_ms_since(started))
        return {"time": time_str, "url": url, "price": session.get("price", ""),
                "reason": reason}

    try:
        # 动态行偏好（复刻 select_seats 开头逻辑）
        if auto_row_preference and row_preference is None:
            labels = detect_row_labels(page)
            if labels:
                row_preference = compute_row_preference(labels)
        seats = collect_seats(page)
        # 选座图没加载出来判断：.seat 元素一个都没有
        if page.locator(".seat").count() == 0:
            reason = "选座图未加载（.seat 元素为 0）"
            _trace("session_eval", time=time_str, ok=False, reason=reason,
                   elapsed_ms=_ms_since(started))
            return {"time": time_str, "url": url, "price": session.get("price", ""),
                    "reason": reason}
        if not seats:
            reason = "无可用座位（全部售罄？）"
            _trace("session_eval", time=time_str, ok=False, reason=reason,
                   elapsed_ms=_ms_since(started))
            return {"time": time_str, "url": url, "price": session.get("price", ""),
                    "reason": reason}
        # 兜底：连动态行偏好都没算出来时，按实际存在的行当偏好，保证连坐可算
        if not row_preference:
            row_preference = sorted({s.row for s in seats})

        centers = detect_center_cols(page, center_col)
        pref_rank = {r.strip(): i for i, r in enumerate(row_preference)}
        n_rows = len(pref_rank)
        for s in seats:
            s._score = seat_score(s, centers, pref_rank, n_rows)

        if force_consecutive:
            candidates = _rank_consecutive(seats, num_seats, row_preference)
        else:
            candidates = _rank_individual(seats, num_seats)
        if not candidates:
            mode = "连续" if force_consecutive else "独立"
            reason = f"{num_seats} 个{mode}可售座位不足"
            _trace("session_eval", time=time_str, ok=False, reason=reason,
                   available_seats=len(seats), elapsed_ms=_ms_since(started))
            return {"time": time_str, "url": url,
                    "price": session.get("price", ""),
                    "reason": reason}

        batch = candidates[0]
        batch.sort(key=lambda s: (s.row, s.col))
        avg = sum(s._score for s in batch) / len(batch)
        top = max(s._score for s in batch)
        picked = [(s.row, s.col) for s in batch]
        print(f"[range-eval] {time_str} → 批次 {picked}  均分 {avg:.3f}")

        # 最佳位置区域硬性条件：偏好前 3 排 × 中心列 ±3，凑 num_seats 张连坐。
        # 该场次能否在区域内凑出可行批次 → zone_batch 非空（区外最优也算进去）。
        zseats = _filter_zone_seats(seats, row_preference, centers)
        if force_consecutive:
            zone_batches = _rank_consecutive(zseats, num_seats, row_preference)
        else:
            zone_batches = _rank_individual(zseats, num_seats)
        zone_batch = zone_batches[0] if zone_batches else []
        zone_picked = [(s.row, s.col) for s in zone_batch]
        zone_avg = (sum(s._score for s in zone_batch) / len(zone_batch)
                    if zone_batch else None)
        if zone_picked:
            zone_desc = "/".join(
                f"{r}:列{int(_center_for(centers, r)) - 3}~{int(_center_for(centers, r)) + 3}"
                for r in row_preference[:3]
            )
            print(f"[range-eval] {time_str} 最佳区域 "
                  f"(行 {'/'.join(row_preference[:3])} {zone_desc}) "
                  f"内最优批次 {zone_picked}  均分 {zone_avg:.3f} ✓")
        candidates_rc = [[(s.row, s.col) for s in b] for b in candidates]
        zone_candidates_rc = [[(s.row, s.col) for s in b] for b in zone_batches]
        _trace("session_eval", time=time_str, ok=True, url=url,
               available_seats=len(seats), best=picked,
               avg_score=round(avg, 4), top_score=round(top, 4),
               zone_batch=zone_picked,
               zone_avg=round(zone_avg, 4) if zone_avg is not None else None,
               candidates=len(candidates_rc),
               zone_candidates=len(zone_candidates_rc),
               elapsed_ms=_ms_since(started))
        return {"time": time_str, "url": url, "price": session.get("price", ""),
                "batch": picked, "avg_score": avg, "top_score": top,
                "zone_batch": zone_picked, "zone_avg": zone_avg,
                "candidates": candidates_rc,
                "zone_candidates": zone_candidates_rc}
    except Exception as e:
        reason = f"评估异常: {e!r}"
        _trace("session_eval", time=time_str, ok=False, reason=reason,
               elapsed_ms=_ms_since(started))
        return {"time": time_str, "url": url, "price": session.get("price", ""),
                "reason": reason}


def _select_batch_fast(page: Page, batch: list[tuple[str, int]],
                       click_delay: float = 0.05) -> tuple[bool, int, str]:
    """快速点选预先算好的候选批次（不再全图扫描/重新评分）。

    先检查所有座位仍可售再点击，避免点了一半失败；返回
    (ok, 已点中数量, 失败原因)。同场次抢座时要快，所以点击间隔很小。
    """
    locs = []
    for row, col in batch:
        loc = page.locator(
            f".seat.selectable[data-row-id='{row}'][data-column-id='{col}']").first
        if loc.count() == 0:
            return False, 0, f"座位 {row}{col} 已不可售"
        locs.append((row, col, loc))
    picked = []
    for row, col, loc in locs:
        try:
            loc.click(timeout=1500)
        except Exception as e:
            err = str(e).lower()
            if "intercept" in err or "modal" in err or "obscures" in err:
                close_xseats_notice_modal(page)
                try:
                    loc.click(timeout=1500)
                except Exception as e2:
                    return False, len(picked), f"点击座位 {row}{col} 失败: {e2!r}"
            else:
                return False, len(picked), f"点击座位 {row}{col} 失败: {e!r}"
        picked.append(f"{row}{col}")
        if click_delay:
            time.sleep(click_delay)
    print(f"[seat] 手动选中: {picked}")
    return True, len(picked), ""


def _try_lock_session(page: Page, session: dict,
                      num_seats: int, force_consecutive: bool,
                      row_preference: list[str] | None,
                      center_col: float | None,
                      auto_row_preference: bool,
                      confirm: bool,
                      zone_only: bool = False,
                      preloaded_ev: dict | None = None) -> str:
    """进一个场次：评估可售性 → pick 座位 → 锁票（或 dry-run 停点）。

    confirm=False: 评估成功就 pick + stop_before_confirm（dry-run 对第一名用）
    confirm=True : pick + check confirm btn + click 真锁
    zone_only=True: 只接受在"最佳位置区域"内的批次——评估出 zone_batch 才继续，
                   并**精确点选区域批次**（不是全局最优批次）。用于范围模式
                   "第一场落入最佳区域就锁"的硬性条件，顺延场次同样走区域。

    抢座优化：同场次内一次评估会排出多个候选批次；若某批座位在点选前已被
    别人抢走（或点击后页面明确提示座位不可售），立刻在同一场次换下一批，
    不会先跳到下一场次；刷新选座图后重新评估最新可售座位继续尝试（有上限）。

    Returns:
      "locked"                  — 已验证锁票成功（或 dry-run 已 pick 停点）。停止后续场次。
      "failed_before_click"     — 可售性/先导检查失败（或同场候选都抢不到，订单未创建），
                                  未创建订单，可安全顺延到下一场。
      "unverified_after_click"  — 已点击确认但未确认到订单，绝不能顺延（防双锁）。
    """
    time_str = session["time"]
    max_lock_attempts = 4  # 同一场次最多真正点中座位并尝试确认的次数
    max_refreshes = 2      # 刷新选座图重新评估的次数上限（每次刷新有网络开销）
    lock_attempts = 0
    refreshes = 0

    # 命中区域模式时，run_range_mode 刚评估完目标场次，页面还停在它的选座图；
    # 复用这份结果可省掉一次 goto + networkidle（抢座时这几秒很关键）。
    first_ev = preloaded_ev if (
        preloaded_ev is not None
        and "reason" not in preloaded_ev
        and _page_url(page) == session["url"]
    ) else None

    while lock_attempts < max_lock_attempts and refreshes <= max_refreshes:
        if first_ev is not None:
            ev = first_ev
            first_ev = None
        else:
            ev = _evaluate_session(page, session, num_seats, force_consecutive,
                                   row_preference, center_col, auto_row_preference)
        if "reason" in ev:
            print(f"[lock] {time_str} 不可行: {ev['reason']}")
            _trace("session_result", time=time_str, result="failed_before_click",
                   reason=ev["reason"])
            return "failed_before_click"
        if zone_only and not ev.get("zone_batch"):
            print(f"[lock] {time_str} 无最佳区域批次，不锁")
            _trace("session_result", time=time_str, result="failed_before_click",
                   reason="无最佳区域批次")
            return "failed_before_click"

        candidates = ev.get("zone_candidates" if zone_only else "candidates") or []
        if not candidates:
            one = ev.get("zone_batch" if zone_only else "batch") or []
            if one:
                candidates = [one]
        if not candidates:
            print(f"[lock] {time_str} 没有可尝试的候选批次")
            return "failed_before_click"

        for cand in candidates:
            cand_str = "".join(f"{r}{c}" for r, c in cand)
            sel_started = time.perf_counter()
            try:
                ok, clicked, why = _select_batch_fast(page, cand)
            except Exception as e:
                ok, clicked, why = False, 0, f"选座异常: {e!r}"
            _trace("seat_select", time=time_str, batch=cand_str, ok=ok,
                   clicked=clicked, reason=why, elapsed_ms=_ms_since(sel_started))
            if not ok:
                print(f"[lock] {time_str} 候选批次 {cand_str} 选座失败: {why}")
                if clicked > 0:
                    # 已经点中部分座位，刷新页面清掉选中状态再重选
                    lock_attempts += 1
                    break
                # 一个都没点上：同页立即试下一批（最快，不计入锁票尝试次数）
                continue
            if not confirm:
                stop_before_confirm(page)
                return "locked"

            # 真锁：click 发出前失败可顺延（RuntimeError）；点击后页面明确提示
            # 座位不可售（SeatsTakenError）可安全换下一批；其他未确认状态必须
            # 中止顺延（防双锁），且不能报成功。
            lock_attempts += 1
            try:
                click_confirm(page)
            except SeatsTakenError as e:
                print(f"[lock] {time_str} {e}，立即刷新换下一批座位")
                break
            except OrderUnverifiedError:
                _trace("session_result", time=time_str,
                       result="unverified_after_click")
                return "unverified_after_click"
            except Exception as e:
                print(f"[lock] {time_str} click_confirm 失败: {e!r}")
                _trace("seat_select", time=time_str, phase="confirm_precondition",
                       batch=cand_str, ok=False, reason=str(e))
                break
            _trace("session_result", time=time_str, result="locked")
            return "locked"
        else:
            # 本轮候选批次全部选座失败（一个都没点上）：刷新后再看最新可售座位
            print(f"[lock] {time_str} 候选批次都不可售，刷新选座图重试...")

        if lock_attempts >= max_lock_attempts:
            break
        refreshes += 1
        if refreshes > max_refreshes:
            break
        # 下一轮 while 用 _evaluate_session 重新 goto 刷新最新可售座位
    print(f"[lock] {time_str} 同场次候选座位均已不可用")
    _trace("session_result", time=time_str, result="failed_before_click",
           reason="同场次候选座位均已不可用", lock_attempts=lock_attempts,
           refreshes=refreshes)
    return "failed_before_click"


def run_range_mode(page: Page, args):
    """时间范围模式：逐场评估，第一场落入"最佳区域"即停并锁票。

    - 逐场评估按**时间升序**（_find_sessions_in_range 已排好）。
    - 硬性条件：某场能在"最佳位置区域"（偏好前 3 排 × 中心列 ±3）内凑出
      num_seats 张连坐 → 记为 satisfied，**不再检查后续场次**，直接处理它。
    - 没有一场满足硬性条件 → 退回"按最优座位质量排行锁最好"兜底。
    - --confirm 锁票失败时顺延：命中区域模式按后续场次时间顺序，兜底模式按排行。
    """
    date_norm = _normalize_date(args.show_date or "今天")
    row_pref = ([r.strip() for r in args.row_preference.split(",") if r.strip()]
                if args.row_preference else None)
    start_min, end_min = _parse_time_range(args.show_time_range)
    imax_only = bool(getattr(args, "imax_only", False))
    print(f"[range] date={date_norm} 电影={args.movie_id or '(全部)'} "
          f"票数={args.num_seats} 连坐={args.force_consecutive}"
          + (" | 仅 IMAX" if imax_only else ""))

    # 1. 切到目标日期 tab（复刻 click_showtime 的流程）
    if date_norm:
        _click_date_tab(page, date_norm)
        time.sleep(2.0)
        close_app_promo_modal(page)

    # 2. 枚举范围内场次
    sessions, _ = _find_sessions_in_range(
        page, start_min, end_min, date_norm, args.movie_id)
    if not sessions:
        available = _dump_available_showtimes(page)
        shot(page, "99_showtime_not_found")
        rows = [a for a in available if 'time' in a]
        avail_str = ("\n".join(
            f"  [{a.get('btnText', '?')}] time={a.get('time', '')} "
            f"price=¥{a.get('price', '')}" for a in rows)
            if rows else "  (没扫到带时间的行)")
        raise RuntimeError(
            f"时间范围 {args.show_time_range}（{date_norm}）内没有可选场次。\n"
            f"页面上扫到的场次:\n{avail_str}\n"
            f"HTML: {CACHE_DIR}/page.html")
    for s in sessions:
        print(f"    ✓ {s['time']}"
              + (f" {s.get('hall', '')}" if s.get('hall') else "")
              + (f" ¥{s['price']}" if s.get('price') else "")
              + f"  {s['url'][:80]}")
    _trace("range_start", date=date_norm, movie_id=args.movie_id or "",
           time_range=args.show_time_range, num_seats=args.num_seats,
           force_consecutive=args.force_consecutive, imax_only=imax_only,
           sessions=[{"time": s["time"], "price": s.get("price", ""),
                      "hall": s.get("hall", ""),
                      "imax": bool(s.get("imax"))} for s in sessions])

    # 2.5 仅 IMAX：非 IMAX 场次直接跳过，不用评估最佳座位
    if imax_only:
        skipped = sum(1 for s in sessions if not s.get("imax"))
        if skipped:
            print(f"[range] --imax-only：跳过 {skipped} 场非 IMAX "
                  f"（剩 {len(sessions) - skipped} 场 IMAX）")
        sessions = [s for s in sessions if s.get("imax")]
        if not sessions:
            raise RuntimeError(
                f"时间范围 {args.show_time_range}（{date_norm}）内没有 IMAX 场次"
                f"（--imax-only 只订 IMAX 厅）。")

    shot(page, "10_range_candidates")

    # 3. 逐场评估（时间升序），最佳区域硬性条件短路：
    #    "如果检查的第一场就落入最佳区域 → 不再检查下一场，直接锁票"
    print("[range] 逐场评估（时间升序）。最佳区域 = 偏好前3排 × 中心列±3，"
          "第一场能凑出连坐即停。")
    satisfied, evaluated = None, []
    for s in sessions:
        ev = _evaluate_session(page, s, args.num_seats, args.force_consecutive,
                               row_pref, args.center_col,
                               args.auto_row_preference)
        evaluated.append(ev)
        if "reason" in ev:
            print(f"[range] {ev['time']} 排除: {ev['reason']}")
            continue
        batch_str = "".join(f"{r}{c}" for r, c in ev["batch"])
        in_zone = bool(ev.get("zone_batch"))
        print(f"[range] {ev['time']} 最优批次 {batch_str} 均分 {ev['avg_score']:.3f}"
              + (" — 落入最佳区域 ✓" if in_zone else " — 不在最佳区域，继续下一场"))
        if in_zone:
            satisfied = ev
            break

    # 没有一场满足硬性条件 → 退回"按最优座位质量排行锁最好"兜底
    if satisfied is None:
        ranked = [ev for ev in evaluated if "reason" not in ev]
        ranked.sort(key=lambda e: (-e["avg_score"], e["time"]))  # 平分时时间早先
        print("\n[range] 无场次落入最佳区域，退回按最优座位质量排行:")
        for i, ev in enumerate(ranked, 1):
            batch = "".join(f"{r}{c}" for r, c in ev["batch"])
            print(f"  #{i} {ev['time']}"
                  + (f" ¥{ev.get('price', '')}" if ev.get('price') else "")
                  + f"  批次 {batch}  均分 {ev['avg_score']:.3f}"
                  + ("  ← 选" if i == 1 else ""))
        if not ranked:
            raise RuntimeError(
                "范围内每场都评不出可售座位。\n" + "\n".join(
                    f"  {ex['time']}: {ex['reason']}" for ex in evaluated))
        target = ranked[0]
        fallback = True
    else:
        target = satisfied
        fallback = False
        print(f"[range] 第一场 {target['time']} 落入最佳区域 → "
              "不再检查后续场次")

    # 4. 锁定或 dry-run
    if args.confirm:
        # 顺延顺序：命中区域模式 = 该场起按时间顺序（它本身 + 后续所有场）；
        #           兜底模式 = 按排行名次。
        if fallback:
            order = [{"time": ev["time"], "url": ev["url"]} for ev in ranked]
            print(f"[range] --confirm：锁排行第一 {target['time']}，"
                  "失败顺延下一名")
        else:
            idx = next(i for i, s in enumerate(sessions)
                       if s["time"] == target["time"])
            order = [{"time": s["time"], "url": s["url"]}
                     for s in sessions[idx:]]
            print(f"[range] --confirm：锁第一场命中区域 {target['time']}，"
                  "失败顺延后续场次")
        _trace("range_target", target=target["time"], fallback=fallback,
               order=[o["time"] for o in order])
        for pos, session in enumerate(order):
            # 命中区域模式：第一步就是刚评估完的 satisfied 场次，页面仍停在
            # 该场选座图，复用评估结果省一次重载（抢座关键路径）。
            pre = satisfied if (pos == 0 and not fallback) else None
            res = _try_lock_session(
                page, session, args.num_seats, args.force_consecutive,
                row_pref, args.center_col, args.auto_row_preference,
                confirm=True, zone_only=not fallback, preloaded_ev=pre)
            if res == "unverified_after_click":
                print("[range] 已点击确认但未确认到订单，停止顺延（防双锁）")
                return
            if res == "locked":
                return
        raise RuntimeError("范围内所有目标场次都锁票失败（见上方逐场原因）。")
    else:
        _trace("range_target", target=target["time"], fallback=fallback,
               dry_run=True)
        print(f"[range] dry-run：停在被选场次 {target['time']} 确认前")
        session = {"time": target["time"], "url": target["url"]}
        _try_lock_session(page, session, args.num_seats, args.force_consecutive,
                          row_pref, args.center_col, args.auto_row_preference,
                          confirm=False, zone_only=not fallback,
                          preloaded_ev=satisfied if not fallback else None)


def click_showtime(page: Page, show_id: str | None, target_time: str | None,
                   target_date: str | None = None, movie_id: str | None = None):
    """点开场次。

    两种方式（按顺序尝试）：
    1. 直读 row 内的 xseats URL，page.goto 直接进 — 跳过 modal dance
    2. 走老路径：click row 的 buy-btn → modal → "直接选座购票"

    Args:
      target_time: '19:30'
      target_date: '2026-08-25' / '今天' / ...
      movie_id: 过滤 movieId=...
    """
    print(f"[nav] click showtime (show_id={show_id}, time={target_time}, "
          f"date={target_date}, movie_id={movie_id})")

    # 0) 把友好日期转成 YYYY-MM-DD
    target_date_norm = _normalize_date(target_date)
    # 关闭首次进 cinema 页可能残留的 modal
    close_app_promo_modal(page)

    target = target_time or show_id or ""

    # 0.5) 指定了日期就点 date tab — 否则 find_xseats 只看到今天的场次
    if target_date_norm:
        _click_date_tab(page, target_date_norm)
        # 关键：tab 切换后 cinema 页要重新渲染该日期的 showtime 表，旧表在新数据来前可能还在
        # 等到旧的目标时间行消失 / 新的出现（不依赖网络层）
        time.sleep(2.0)
        close_app_promo_modal(page)

    # 1) 直读 URL 跳转 — 强行优先于 click+modal
    if target:
        url = _find_xseats_url_for_showtime(page, target, target_date_norm, movie_id)
        if url:
            print(f"[nav] 直跳 xseats URL: {url}")
            page.goto(url, wait_until="domcontentloaded")
            _wait_networkidle(page, timeout=5000)
            shot(page, "04_xseats")
            return

    # 1.5) 严格匹配失败 → 尝试 ±60min 内最近场次（用户确认的设计）
    if target and target_date_norm and movie_id:
        near_url, near_info = _find_nearest_xseats_url(
            page, target, target_date_norm, movie_id, tolerance_min=60
        )
        if near_url:
            print(f"[nav] ⚠️ 目标 {target} 没场次，"
                  f"就近跳 xseats URL: {near_url}")
            page.goto(near_url, wait_until="domcontentloaded")
            _wait_networkidle(page, timeout=5000)
            shot(page, "04_xseats")
            return
        # near_info 存在说明有候选但都超容差 → 继续到下面报错路径，会列出可用场次

    # 2) 兜底：click 行 + 走 modal — 仅在 find_xseats 真的找不到时执行
    print("[nav] 走 click+modal 兜底路径（find_xseats 没找到）")
    booking_selectors = [
        f"tr:has-text('{target}') [data-act='show-click']",
        f"tr:has-text('{target}') span.buy-btn",
        f"tr:has-text('{target}') [class*='buy-btn']",
        f"tr:has-text('{target}') span:has-text('选座购票')",
        f"li:has-text('{target}') [data-act='show-click']",
        f"li:has-text('{target}') span.buy-btn",
        # 没有 'time' 的全局 fallback — 容易点错电影
        "[data-act='show-click']",
        "span.buy-btn",
        "[class*='buy-btn']",
        "a:has-text('选座购票')",
        "button:has-text('选座购票')",
    ]
    clicked = False
    for sel in booking_selectors:
        # 用 get_by_role / .first 改为遍历查 visible
        loc = page.locator(sel)
        n = loc.count()
        for i in range(n):
            try:
                el = loc.nth(i)
                if not el.is_visible(timeout=300):
                    continue
                # 不在 modal 里
                in_modal = el.evaluate(
                    "el => !!el.closest("
                    "'[class*=\"modal\" i],[class*=\"popup\" i],[role=\"dialog\"]')"
                )
                if in_modal:
                    continue
                el.click(timeout=3000)
                clicked = True
                print(f"[nav] 兜底点击: {sel} (idx={i})")
                break
            except Exception:
                continue
        if clicked:
            break
    if clicked:
        # modal 弹出后点"直接选座购票"
        _wait_networkidle(page, timeout=5000)
        time.sleep(1)
        bypass_selectors = [
            "a:has-text('直接选座购票')",
            "button:has-text('直接选座购票')",
            "[class*='popup']:has-text('直接选座购票')",
            "text=直接选座购票",
        ]
        for sel in bypass_selectors:
            try:
                el = page.locator(sel).first
                if el.count() > 0 and el.is_visible(timeout=2000):
                    el.click()
                    print(f"[nav] 绕过 APP 浮窗: {sel}")
                    _wait_networkidle(page, timeout=5000)
                    shot(page, "04_xseats")
                    return
            except Exception:
                continue

    if not clicked:
        # 兜底：把页面上所有场次打出来
        available = _dump_available_showtimes(page)
        shot(page, "99_showtime_not_found")
        # 区分 _xseats 旁路 / _skip / 正常行
        rows = [a for a in available if 'time' in a]
        xseats_links = [a for a in available if a.get('_xseats')]
        skipped = [a for a in available if a.get('_skip')]

        avail_str = ""
        # 优先用 _find_nearest 已经整理过的 available_times（更精炼）
        try:
            _ni = near_info  # 可能未定义（target_date_norm 或 movie_id 为空时跳过 nearest）
        except NameError:
            _ni = None
        if _ni and _ni.get('available_times'):
            avail_str += (
                f"[find-nearest] ±{_ni.get('tolerance_min', 60)}min 容差内无场次。"
                f"{target_date_norm or '该日期'} {movie_id or '该电影'} "
                f"实际可用场次:\n  "
                + ", ".join(_ni['available_times'])
                + "\n"
            )
        if rows:
            avail_str += "\n[正常行]\n" + "\n".join(
                f"  [{a.get('btnText','?')}] time={a.get('time','')} "
                f"price=¥{a.get('price','')} href={a.get('href','')[:80]}\n"
                f"    text: {a.get('text','')[:120]}"
                for a in rows
            )
        if xseats_links:
            avail_str += "\n\n[xseats 直链]\n" + "\n".join(
                f"  {a['href']} (text='{a.get('text','')}')"
                for a in xseats_links
            )
        if skipped:
            avail_str += "\n\n[被跳过的按钮]\n" + "\n".join(
                f"  [{a.get('_skip')}] {a.get('text','')} <{a.get('tag','')}>"
                for a in skipped[:10]
            )
        if not avail_str:
            avail_str = "  (没扫到任何东西 — 看 .cache/page.html + 截图)"

        raise RuntimeError(
            f"找不到场次 time={target_time!r} date={target_date!r} "
            f"movie_id={movie_id!r}。\n{avail_str}\n"
            f"截图: {SCREENSHOT_DIR}/99_showtime_not_found.png\n"
            f"HTML: {CACHE_DIR}/page.html"
        )

    # 2) 等"扫码下载APP"浮窗出现
    _wait_networkidle(page, timeout=5000)
    time.sleep(1)  # 浮窗动画
    shot(page, "03_popup")

    # 3) 点浮窗里的"直接选座购票"链接绕过 APP 推荐
    bypass_selectors = [
        "a:has-text('直接选座购票')",
        "button:has-text('直接选座购票')",
        "[class*='popup']:has-text('直接选座购票')",
        "text=直接选座购票",
    ]
    bypassed = False
    for sel in bypass_selectors:
        loc = page.locator(sel).first
        if loc.count() > 0 and loc.is_visible(timeout=2000):
            loc.click()
            bypassed = True
            print(f"[nav] 绕过 APP 浮窗: {sel}")
            break
    if not bypassed:
        print("[!] 没找到'直接选座购票'链接，可能页面已直达 xseats 或弹窗不同")
    _wait_networkidle(page, timeout=5000)
    shot(page, "04_xseats")


def wait_seat_map(page: Page):
    """等选座图加载。猫眼选座图通常是 canvas 或 SVG，监听特定 class 出现。"""
    print("[wait] 选座图加载…")
    # 占位选择器 — 实际 class 需要看 DOM
    seat_selectors = [
        ".seat-map",
        "[class*='seatMap']",
        "[class*='seat-map']",
        ".seats-wrapper",
        "canvas",  # 兜底：canvas 出现就当作加载完
    ]
    deadline = time.time() + 20
    while time.time() < deadline:
        for sel in seat_selectors:
            if page.locator(sel).first.is_visible(timeout=200):
                print(f"[wait] 选座图就绪: {sel}")
                # 选座图就位 → 关掉"您选的是 X 场次"提示 modal
                # （不每次都弹，但触发了不点掉会拦住 .seat.selectable click）
                close_xseats_notice_modal(page)
                return
        time.sleep(0.5)
    print("[!] 20s 内未检测到选座图，继续往下走（可能选择器失效）")
    shot(page, "03b_seat_map_missing")


def select_seats(page: Page, seats_spec: list[str] | None, auto: str,
                 num_seats: int = 2, force_consecutive: bool = True,
                 row_preference: list[str] | None = None,
                 center_col: float | None = None,
                 auto_row_preference: bool = True):
    """选座位。

    seats_spec 非空：每项形如 "A排6座" 或 "A6"，按用户指定选。
    seats_spec 为空：按 auto 策略自动挑。

    auto_row_preference=True 时（默认），从 DOM 检测排数 + 自动算行偏好，
    忽略传入的 row_preference。传 False 时用 row_preference 字面值。

    DOM 知识（实测）：
    - 可售:  <span class="seat selectable" data-row-id="A" data-column-id="6" data-st="N">
    - 已售:  <span class="seat sold"       data-row-id="A" data-column-id="6" data-st="LK">
    - 已选:  <span class="seat selected"   ...>  (点击后由 JS 加上)
    """
    # 自动行偏好：检测后排数 + 动态计算（推荐，适配任意影厅）
    if auto_row_preference and row_preference is None:
        row_labels = detect_row_labels(page)
        if row_labels:
            row_preference = compute_row_preference(row_labels)
            print(f"[seat] 自动检测 {len(row_labels)} 排 ({row_labels})，"
                  f"偏好: {row_preference}")
    if seats_spec:
        picked = []
        for spec in seats_spec:
            # 解析 "A排6座" / "A6" / "6排4座"（数字行号也常见）
            import re
            m = re.match(r"([^\s排座]+)\s*排?\s*(\d+)\s*座?", spec)
            if not m:
                raise ValueError(
                    f"座位格式应为 'X排Y座'（X 是行 ID，如 A / 6；Y 是数字），"
                    f"收到: {spec!r}")
            row, col = m.group(1).upper(), m.group(2)
            sel = f".seat.selectable[data-row-id='{row}'][data-column-id='{col}']"
            loc = page.locator(sel).first
            if loc.count() == 0:
                # 调试：找最近的可售座位
                nearby = page.locator(
                    f".seat.selectable[data-row-id='{row}']").all()
                cols = [s.get_attribute("data-column-id") for s in nearby[:5]]
                raise RuntimeError(
                    f"座位 {spec} 找不到或不可售。"
                    f"行 {row} 的可售座位列号样例: {cols}")
            loc.click()
            picked.append(f"{row}{col}")
            time.sleep(0.2)
        print(f"[seat] 手动选中: {picked}")
    elif auto in ("middle", "first", "best"):
        # 旧版快速策略 — 向后兼容
        n = auto_n_for(auto)
        all_seats = page.locator(".seat.selectable").all()
        # 提取行/列信息
        seats = []
        for s in all_seats:
            row = s.get_attribute("data-row-id") or ""
            col = int(s.get_attribute("data-column-id") or "0")
            seats.append((row, col, s))
        if not seats:
            raise RuntimeError("找不到任何可售座位（'seat.selectable' 选择器失效？）")

        if auto == "middle":
            # 按行号排序，挑中间行
            unique_rows = sorted({r for r, _, _ in seats},
                                 key=row_sort_key)
            mid_row = unique_rows[len(unique_rows) // 2]
            row_seats = sorted(
                [(c, s) for r, c, s in seats if r == mid_row],
                key=lambda x: x[0])
            # 从中间偏后开始取 n 个连续座位
            start = max(0, len(row_seats) // 2 - n // 2)
            chosen = row_seats[start:start + n]
            if not chosen:
                chosen = row_seats[:n]  # 行座位不够就取头
            picked_specs = [f"{mid_row}{c}" for c, _ in chosen]
            for _, s in chosen:
                s.click()
                time.sleep(0.2)
        else:
            # first / best: 按行+列排序取前 n 个
            seats.sort(key=lambda x: (row_sort_key(x[0]), x[1]))
            chosen = seats[:n]
            picked_specs = [f"{r}{c}" for r, c, _ in chosen]
            for _, _, s in chosen:
                s.click()
                time.sleep(0.2)
        print(f"[seat] 自动选中 ({auto}): {picked_specs}")
        shot(page, "04_seats_picked")
    elif auto in ("middle", "first", "best"):
        # 旧版快速策略 — 向后兼容（保留是因为 CLI 默认 --auto-seat middle）
        n = auto_n_for(auto)
        all_seats = page.locator(".seat.selectable").all()
        seats = []
        for s in all_seats:
            row = s.get_attribute("data-row-id") or ""
            col = int(s.get_attribute("data-column-id") or "0")
            seats.append((row, col, s))
        if not seats:
            raise RuntimeError("找不到任何可售座位（'.seat.selectable' 选择器失效？）")
        if auto == "middle":
            unique_rows = sorted({r for r, _, _ in seats}, key=row_sort_key)
            mid_row = unique_rows[len(unique_rows) // 2]
            row_seats = sorted(
                [(c, s) for r, c, s in seats if r == mid_row],
                key=lambda x: x[0])
            start = max(0, len(row_seats) // 2 - n // 2)
            chosen = row_seats[start:start + n] or row_seats[:n]
        else:
            seats.sort(key=lambda x: (row_sort_key(x[0]), x[1]))
            chosen = seats[:n]
        for _, _, s in chosen:
            s.click()
            time.sleep(0.2)
        print(f"[seat] 旧版策略 ({auto}) 选中: "
              f"{[f'{r}{c}' for r, c, _ in chosen]}")
        shot(page, "04_seats_picked")
    else:
        # 新版智能选座算法（推荐）
        picks = select_best_seats(page, num_seats, force_consecutive,
                                  row_preference, center_col)
        for s in picks:
            # 防御：click 之前再扫一次（modal 可能在这时才弹）
            close_xseats_notice_modal(page)
            try:
                s.locator.click(timeout=5000)
            except Exception as click_err:
                # modal 可能在 click 中弹出 → 关掉再试一次
                err_str = str(click_err).lower()
                if "intercept" in err_str or "modal" in err_str or "obscures" in err_str:
                    print(f"[seat] click 被 modal 拦截，关闭后重试 {s.row}{s.col}")
                    close_xseats_notice_modal(page)
                    s.locator.click(timeout=5000)
                else:
                    raise
            time.sleep(0.2)
        shot(page, "04_seats_picked")


def auto_n_for(strategy: str) -> int:
    return {"first": 2, "middle": 2, "best": 4}.get(strategy, 2)


def select_best_seats(page: Page, n_seats: int, force_consecutive: bool,
                      row_preference: list[str], center_col: float | None) -> list[Seat]:
    """主选座函数。

    Args:
      n_seats: 票数（1-6）
      force_consecutive: True=N 个必须相邻；False=各自挑最好（不保证相邻）
      row_preference: 行偏好列表，如 ["G","H","F",...]
      center_col: 中心列；None 时自动检测

    Returns: 选中的 Seat 列表（按 row, col 排序）
    """
    pref_rank = {r.strip(): i for i, r in enumerate(row_preference)}
    n_rows = len(pref_rank)

    # 1. 抓可售座位
    seats = collect_seats(page)
    if not seats:
        raise RuntimeError("找不到任何可售座位（'.seat.selectable' 选择器失效？）")
    if n_seats > 6:
        raise ValueError(f"单笔最多 6 张票，收到 --num-seats {n_seats}")
    if n_seats < 1:
        raise ValueError(f"--num-seats 必须 ≥ 1")

    # 2. 中心列（按排检测：列号是每排独立编号的）
    centers = detect_center_cols(page, center_col)

    # 3. 评分
    for s in seats:
        s._score = seat_score(s, centers, pref_rank, n_rows)

    center_preview = {r: round(_center_for(centers, r), 1)
                      for r in row_preference[:3]}
    print(f"[seat] 可售 {len(seats)} 个 | center_cols={center_preview} "
          f"{'(用户指定)' if center_col is not None else '(自动检测，按排)'} | "
          f"n={n_seats} | 强制连坐={force_consecutive}")
    print(f"[seat] 行偏好: {row_preference}")
    # 打印评分最高的 5 个座位预览
    top5 = sorted(seats, key=lambda s: s._score, reverse=True)[:5]
    print(f"[seat] Top-5 预览: {[(f'{s.row}{s.col}', round(s._score, 3)) for s in top5]}")

    # 4. 选座
    if force_consecutive:
        picks = _select_consecutive(seats, n_seats, row_preference)
    else:
        picks = _select_individual(seats, n_seats)

    if not picks:
        mode = "N 个连续" if force_consecutive else f"{n_seats} 个独立"
        raise RuntimeError(
            f"找不到{mode}可售座位。"
            f"试试减小 --num-seats，或去掉 --force-consecutive")

    picks.sort(key=lambda s: (s.row, s.col))
    avg_score = sum(s._score for s in picks) / len(picks)
    print(f"[seat] 选中: {[f'{s.row}{s.col}' for s in picks]} "
          f"(平均分 {avg_score:.3f})")
    return picks


def _rank_consecutive(seats: list[Seat], n_seats: int,
                      row_preference: list[str],
                      limit: int = 40) -> list[list[Seat]]:
    """连坐模式：返回**所有可行连坐批次**，按优劣排序（最佳在前）。

    输入的 seats 只有可售座位，滑动窗口直接滑会跳过中间已售的列——所以窗口内
    必须校验列号严格连续（window[j+1].col == window[j].col + 1），否则两个座位
    中间隔着已售座位，实际并不挨着（实测坑：锁到两个人不在一起）。

    算法：O(rows × cols) 滑动窗口；窗口得分 = 窗口几何中心的评分。
    偶数张（如 4 座）取中间两座的平均分，避免只用第 3 座评分导致窗口
    系统性偏左/偏右。
    排序：得分高优先；平分时行偏好靠前优先；再次平分窗口靠前（i 更小）优先。
    返回多批次用于同场次「座位被抢 → 快速换下一批」。
    """
    by_row = defaultdict(list)
    for s in seats:
        by_row[s.row].append(s)
    for r in by_row:
        by_row[r].sort(key=lambda x: x.col)

    ranked = []
    for row_idx, row_letter in enumerate(row_preference):
        row_letter = row_letter.strip()
        row_seats = by_row.get(row_letter, [])
        if len(row_seats) < n_seats:
            continue
        # 滑动窗口（校验列号物理连续：中间不能有已售跳号）
        for i in range(len(row_seats) - n_seats + 1):
            window = row_seats[i:i + n_seats]
            if any(window[j + 1].col != window[j].col + 1
                   for j in range(n_seats - 1)):
                continue
            if n_seats > 1:
                mid = n_seats // 2
                if n_seats % 2 == 0:
                    # 偶数张：几何中心落在中间两座之间，取两座平均分。
                    score = (window[mid - 1]._score + window[mid]._score) / 2.0
                else:
                    score = window[mid]._score
            else:
                score = window[0]._score
            ranked.append((score, row_idx, i, window))
    ranked.sort(key=lambda t: (-t[0], t[1], t[2]))
    return [t[3] for t in ranked[:limit]]


def _select_consecutive(seats: list[Seat], n_seats: int,
                        row_preference: list[str]) -> list[Seat]:
    """连坐模式：最佳 N 个物理相邻座位组合。"""
    ranked = _rank_consecutive(seats, n_seats, row_preference, limit=1)
    return ranked[0] if ranked else []


def _rank_individual(seats: list[Seat], n_seats: int,
                     limit: int = 40) -> list[list[Seat]]:
    """非连坐模式：返回多组按总分排序的 top-N 批次（不保证相邻）。"""
    ordered = sorted(seats, key=lambda s: (-s._score, s.row, s.col))
    if n_seats == 1:
        return [[s] for s in ordered[:limit]]
    if len(ordered) < n_seats:
        return []
    # 只在评分最高的前 12 个座位里做组合，避免 C(200,6) 爆炸；重试时刷新页面
    # 重新评估会补上更靠后的座位。
    pool = ordered[:min(len(ordered), 12)]
    combos = []
    for combo in itertools.combinations(pool, n_seats):
        total = sum(s._score for s in combo)
        combos.append((total, combo))
    combos.sort(key=lambda t: (-t[0], [(s.row, s.col) for s in t[1]]))
    return [list(c) for _, c in combos[:limit]]


def _select_individual(seats: list[Seat], n_seats: int) -> list[Seat]:
    """非连坐模式：按评分排序，取 top N（可能不挨着）。"""
    return sorted(seats, key=lambda s: s._score, reverse=True)[:n_seats]


def dump_seat_dom(page: Page):
    """debug mode：打印座位图区域的 DOM 结构，找可售/已售/已选 selector。

    打印：
    - xseats 页面整体结构（主要容器 class/id）
    - 行标识 (A/B/C...) 的元素
    - 几类座位的 HTML 片段（可售/已售/已选各一个）
    - "确认选座"按钮 selector
    """
    print()
    print("=" * 60)
    print("  DEBUG: 打印选座页 DOM 结构")
    print("=" * 60)

    # 1. 顶层容器
    containers = page.evaluate("""() => {
        const out = [];
        const els = document.body.querySelectorAll('*');
        // 找几个典型容器
        ['seat-map', 'seats', 'hall', 'cinema-hall', 'xseats', 'screen'].forEach(kw => {
            document.querySelectorAll(`[class*="${kw}"], [id*="${kw}"]`).forEach(el => {
                out.push({
                    tag: el.tagName.toLowerCase(),
                    cls: String(el.className || '').slice(0, 100),
                    id: el.id || '',
                    childCount: el.children.length,
                });
            });
        });
        return out.slice(0, 30);
    }""")
    print("\n[1. 主要容器（class/id 含 seat/seats/hall/xseats/screen）]")
    for c in containers:
        print(f"  <{c['tag']}> class='{c['cls']}' id='{c['id']}' ({c['childCount']} children)")

    # 2. 行标识元素
    rows = page.evaluate("""() => {
        const out = [];
        document.querySelectorAll('*').forEach(el => {
            const t = (el.innerText || '').trim();
            if (/^[A-Za-z0-9]+$/.test(t) && el.children.length === 0) {
                out.push({
                    tag: el.tagName.toLowerCase(),
                    cls: String(el.className || '').slice(0, 80),
                    text: t,
                });
            }
        });
        return out.slice(0, 20);
    }""")
    print("\n[2. 行标识元素（字母或数字行号）]")
    for r in rows:
        print(f"  <{r['tag']}> class='{r['cls']}' text='{r['text']}'")

    # 3. 座位元素 — 抓几个有代表性的（按可视状态分类）
    seats = page.evaluate("""() => {
        const out = {available: [], sold: [], selected: [], unknown: []};
        // 常见的座位元素 class 模式
        const seatSelectors = [
            '[class*="seat"]', 'li[class*="seat"]', 'div[class*="seat"]',
            'a[class*="seat"]', 'svg[class*="seat"]', '[data-seat-id]',
        ];
        const seen = new Set();
        for (const sel of seatSelectors) {
            document.querySelectorAll(sel).forEach(el => {
                const key = el.outerHTML.slice(0, 200);
                if (seen.has(key)) return;
                seen.add(key);
                const cls = String(el.className || '').toLowerCase();
                const ds = el.dataset || {};
                const status = ds.status || ds.state || '';
                let cat = 'unknown';
                if (cls.match(/available|free|selectable|可选|isok|can/)) cat = 'available';
                else if (cls.match(/sold|unavailable|disabled|已售|nosale/)) cat = 'sold';
                else if (cls.match(/selected|active|checked|已选|chosen/)) cat = 'selected';
                else if (status) cat = status;
                if (out[cat].length < 3) {
                    out[cat].push({
                        tag: el.tagName.toLowerCase(),
                        cls: cls.slice(0, 100),
                        id: el.id || '',
                        outerHtml: el.outerHTML.slice(0, 250),
                    });
                }
            });
        }
        return out;
    }""")
    for cat in ['available', 'sold', 'selected', 'unknown']:
        items = seats.get(cat, [])
        print(f"\n[3.{cat}] {len(items)} 个示例")
        for s in items:
            print(f"  <{s['tag']}> class='{s['cls']}' id='{s['id']}'")
            print(f"    {s['outerHtml'][:200]}")

    # 4. 确认按钮
    confirm = page.evaluate("""() => {
        const out = [];
        ['button', 'a', 'div'].forEach(tag => {
            document.querySelectorAll(`${tag}`).forEach(el => {
                const t = (el.innerText || '').trim();
                if (t === '确认选座' || t.startsWith('确认选座')) {
                    out.push({
                        tag: el.tagName.toLowerCase(),
                        cls: String(el.className || '').slice(0, 100),
                        text: t.slice(0, 30),
                    });
                }
            });
        });
        return out;
    }""")
    print("\n[4. 确认选座按钮]")
    if confirm:
        for c in confirm:
            print(f"  <{c['tag']}> class='{c['cls']}' text='{c['text']}'")
    else:
        print("  (没找到 '确认选座' 文字)")

    # 5. 全页面截图
    page.screenshot(path=str(SCREENSHOT_DIR / "debug_seats.png"), full_page=True)
    print(f"\n[5. 全页面截图] {SCREENSHOT_DIR}/debug_seats.png")
    print("\n把上面这些信息贴给我，我就能写准确的 selector 了。")


def stop_before_confirm(page: Page):
    """dry-run：在"确认选座"按钮前停下来，截图让你人工检查。"""
    print()
    print("=" * 60)
    print("  dry-run 停点：已选好座位，未点确认。")
    print(f"  截图见: {SCREENSHOT_DIR}/04_seats_picked.png")
    print("  请打开截图检查：")
    print("    - 选中的座位是不是你想要的？")
    print("    - 右侧总价/场次/影厅信息是否正确？")
    print("    - 确认选座按钮是否已从灰色变橙色（可点）？")
    print("  确认无误后再次运行加 --confirm 才会真锁票。")
    print("=" * 60)
    btn = page.locator(".confirm-btn").first
    if btn.count() > 0:
        cls = btn.get_attribute("class") or ""
        print(f"  [info] 确认按钮 class={cls!r}")
        if "disable" in cls:
            print("  [warn] 确认按钮仍为 disable 状态 — 选座可能没生效")


ORDER_NUMBER_RE = re.compile(r"(?:订单号|订单编号)[:：]?([A-Za-z0-9_-]{4,})")
PAY_COUNTDOWN_RE = re.compile(r"(?:请)?在?(\d+)分钟内完成支付")
STATUS_COUNTDOWN_RE = re.compile(r"\d{1,2}分\d{1,2}秒")
# 订单确认页上可能出现的提交/支付按钮文案（按优先级）。
SUBMIT_ORDER_TEXTS = (
    "提交订单", "确认提交订单", "确认下单", "确认订单", "去支付", "立即支付", "确认支付",
)


def _page_url(page: Page) -> str:
    try:
        return page.url or ""
    except Exception:
        return ""


def _page_text(page: Page, limit: int = 12000) -> str:
    """尽力读取页面可见文本（页面正在导航/已关闭时返回空串）。"""
    try:
        txt = page.evaluate("() => (document.body && document.body.innerText) || ''")
    except Exception:
        try:
            txt = page.inner_text("body", timeout=1000)
        except Exception:
            txt = ""
    return (txt or "")[:limit]


def _detect_order_signal(page: Page, relaxed: bool = False) -> str:
    """检测真实订单/支付信号，返回非空描述串表示已确认下单成功。

    强信号（relaxed=False）：订单号、支付倒计时、「订单提交成功」。
    弱信号（relaxed=True，仅在提交订单后使用）：离开选座页并进入支付/订单页。
    """
    url = _page_url(page)
    low = url.lower()
    on_xseats = "/xseats" in low
    text = re.sub(r"\s+", "", _page_text(page))
    m = ORDER_NUMBER_RE.search(text)
    if m:
        return f"订单号 {m.group(1)}"
    # 选座页本身可能有「请在 X 分钟内完成支付」的提示弹窗（close_xseats_notice_modal
    # 处理过），所以仍停留在 /xseats 时，倒计时必须同时伴随订单已创建的文案才算数。
    order_created_words = any(k in text for k in (
        "待支付", "等待付款", "待付款", "去支付", "立即支付", "确认支付",
        "订单详情", "订单提交成功", "提交订单成功", "下单成功"))
    m = PAY_COUNTDOWN_RE.search(text)
    if m and (not on_xseats or order_created_words):
        return f"支付倒计时 {m.group(1)} 分钟"
    if STATUS_COUNTDOWN_RE.search(text) and (
            not on_xseats or order_created_words) and any(
            k in text for k in ("支付", "待付款", "等待付款", "订单")):
        return "支付倒计时"
    if any(k in text for k in ("订单提交成功", "提交订单成功", "下单成功")):
        return "订单提交成功"
    if relaxed and not on_xseats:
        if any(k in low for k in ("/pay", "cashier", "payment", "/order")):
            if any(k in text for k in ("支付", "付款", "订单")):
                return f"支付/订单页 {url[:120]}"
        if any(k in text for k in (
                "收银台", "去支付", "立即支付", "确认支付", "等待付款", "待付款", "订单详情")):
            return "进入支付/订单页"
    return ""


def _find_clickable_button(page: Page, texts: tuple[str, ...],
                           timeout: float = 0.0) -> dict | None:
    """在页面里找可见且可点击的指定文案按钮，命中后打 data 属性便于定位。

    timeout > 0 时轮询等待（页面渲染 / 按钮从 disable 变可点）。
    """
    deadline = time.time() + timeout
    while True:
        try:
            found = page.evaluate(r"""(texts) => {
                const compact = s => String(s || '').replace(/\s+/g, '');
                const want = texts.map(compact);
                const els = Array.from(document.querySelectorAll(
                    'button, a, div, span, p, input[type="button"], input[type="submit"], [role="button"]'));
                let best = null;
                for (const el of els) {
                    const txt = compact(el.innerText || el.value || '');
                    if (!txt) continue;
                    const exact = want.includes(txt);
                    const prefix = want.some(w => txt.startsWith(w) && txt.length <= w.length + 8);
                    if (!exact && !prefix) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                    const cls = String(el.className || '');
                    if (/(^|[\s_-])disable(d)?($|[\s_-])/i.test(cls)) continue;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden'
                        || style.pointerEvents === 'none') continue;
                    const tag = el.tagName.toLowerCase();
                    const isButton = tag === 'button' || tag === 'a'
                        || el.getAttribute('role') === 'button' || /btn|button/i.test(cls);
                    const score = (exact ? 0 : 100)
                        + (isButton ? 0 : 50)
                        + Math.min(el.children.length, 10)
                        + (rect.width * rect.height) / 100000;
                    if (!best || score < best.score) {
                        best = {el, score, text: txt.slice(0, 40), tag, cls: cls.slice(0, 80)};
                    }
                }
                if (!best) return null;
                document.querySelectorAll('[data-gofer-click-target]')
                    .forEach(e => e.removeAttribute('data-gofer-click-target'));
                best.el.setAttribute('data-gofer-click-target', '1');
                best.el.scrollIntoView({block: 'center', inline: 'center'});
                return {text: best.text, tag: best.tag, cls: best.cls};
            }""", list(texts))
            if found:
                return found
        except Exception:
            found = None
        if time.time() >= deadline:
            return None
        time.sleep(0.3)


def _click_found_button(page: Page, found: dict):
    loc = page.locator("[data-gofer-click-target='1']").first
    try:
        loc.click(timeout=5000)
    finally:
        try:
            page.evaluate(
                "() => document.querySelectorAll('[data-gofer-click-target]')"
                ".forEach(e => e.removeAttribute('data-gofer-click-target'))")
        except Exception:
            pass


def _wait_page_settle(page: Page, timeout: float = 6.0):
    try:
        page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
    except Exception:
        pass
    _wait_networkidle(page, timeout=min(int(timeout * 1000), 5000))


# 选座/提交时被抢座的明确提示（仅检测点击后**新出现**的文案，避免静态图例误判）。
SEAT_REJECT_TEXTS = (
    "已被抢", "已被预订", "已被占用", "已被购买", "已被其他", "已被他人",
    "座位已售", "座位已售出", "座位已锁定", "座位被占", "已被锁定",
    "选座失败", "手慢了", "请重新选座", "请重新选择座位", "重新选择座位",
)


def _detect_seat_rejection(page: Page, before_text: str) -> str:
    """点击后页面是否**新出现**座位被抢/不可售的明确提示。"""
    text = _page_text(page)
    if not text:
        return ""
    for word in SEAT_REJECT_TEXTS:
        if word in text and word not in before_text:
            if _detect_order_signal(page):
                return ""
            return word
    return ""


def _find_order_page(context: BrowserContext, original: Page,
                     before_ids: set[int], before_url: str,
                     before_text: str,
                     timeout: float = 12.0) -> Page | None:
    """等待点击确认选座后的订单确认页：可能在原 tab 跳转，也可能新开 tab/popup。

    若页面明确提示座位已被抢/不可售（且无订单信号），抛 SeatsTakenError，
    让调用方立即刷新选座图换下一批座位（订单未创建，不会双锁）。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        # 1) 新开 tab/popup（context.pages 包含原 page，排除点击前的）
        try:
            pages = [p for p in context.pages if not p.is_closed()]
        except Exception:
            pages = []
        for p in reversed(pages):
            if id(p) in before_ids:
                continue
            u = _page_url(p)
            if u and u != "about:blank":
                print(f"[lock] 检测到新页面: {u[:120]}")
                return p
        # 2) 原页面跳转
        u = _page_url(original)
        if u and u != before_url:
            print(f"[lock] 页面已跳转: {u[:120]}")
            return original
        # 3) 被抢座/不可售的明确拒绝提示 → 可安全重选下一批
        rej = _detect_seat_rejection(original, before_text)
        if rej:
            print(f"[lock] 页面提示座位不可售（{rej}），未创建订单，准备换下一批")
            raise SeatsTakenError(f"所选座位已被抢/不可售（{rej}）")
        # 4) 同 URL 单页应用 / 弹层：出现订单信号或提交订单按钮
        if _detect_order_signal(original):
            return original
        if _find_clickable_button(original, SUBMIT_ORDER_TEXTS):
            print("[lock] 页面出现订单确认按钮")
            return original
        time.sleep(0.15)
    return None


def _scan_order_signal(context: BrowserContext, preferred: Page,
                       relaxed: bool) -> tuple[Page | None, str]:
    """优先检查 preferred 页，再检查其他页（提交后可能又开新 tab）。"""
    pages = [preferred]
    try:
        pages += [p for p in reversed(context.pages)
                  if p is not preferred and not p.is_closed()]
    except Exception:
        pass
    for p in pages:
        try:
            if p.is_closed():
                continue
        except Exception:
            pass
        sig = _detect_order_signal(p, relaxed=relaxed)
        if sig:
            return p, sig
    return None, ""


def _mark_unverified(msg: str, page: Page | None = None):
    if page is not None:
        shot(page, "05_order_unverified")
    _trace("confirm", result="unverified", reason=msg,
           page_url=_page_url(page) if page is not None else "")
    print(f"[lock] 未确认订单：{msg}")
    raise OrderUnverifiedError(msg)


def click_confirm(page: Page):
    """真点确认选座 → 进入订单确认页 → 提交订单，并验证真实订单信号。

    DOM 知识（实测）：
    - 按钮: <div class="confirm-btn disable">确认选座</div>
    - 选中座位后 'disable' class 自动移除，按钮变橙红可点
    - 点击后可能同 tab 跳转，也可能新开 tab/popup 进入订单确认页（issue #13）

    只有检测到订单号 / 支付倒计时 / 支付页才打印 `[lock] 已锁票成功`；
    否则打印 `[lock] 未确认订单：...` 并抛 OrderUnverifiedError，由调用方
    停止顺延（防双锁），Gofer 归类为 Unverified 而不是 Ok。
    """
    confirm_started = time.perf_counter()
    btn = page.locator(".confirm-btn").first
    if btn.count() == 0:
        _trace("confirm", result="precondition_error",
               reason="找不到确认按钮 .confirm-btn")
        raise RuntimeError("找不到确认按钮（.confirm-btn 选择器失效？）")
    # 等 disable 类消失（按钮变可点）
    deadline = time.time() + 5
    while time.time() < deadline:
        cls = btn.get_attribute("class") or ""
        if "disable" not in cls:
            break
        time.sleep(0.2)
    else:
        reason = (f"确认按钮 5s 内未脱离 disable 状态。"
                  f"当前 class={btn.get_attribute('class')!r}，可能没选够座位或被风控")
        _trace("confirm", result="precondition_error", reason=reason)
        raise RuntimeError(reason)

    context = page.context
    before_url = _page_url(page)
    before_ids = {id(p) for p in context.pages}
    before_text = _page_text(page)
    print("[lock] 点击确认选座...")
    try:
        btn.click()
    except Exception as e:
        # 点击可能已经发出（例如等待导航超时），保守按未确认处理，绝不顺延。
        _mark_unverified(f"点击确认选座时出错，未确认到订单: {e!r}", page)

    # —— click 已发出：后续任何失败都只能算「未确认订单」，不能顺延 ——
    try:
        order_page = _find_order_page(context, page, before_ids, before_url,
                                      before_text, timeout=12.0)
        if order_page is None:
            _mark_unverified(
                "已点击确认选座，未确认到订单（仍停留在选座页，未进入订单确认页）",
                page)
        _wait_page_settle(order_page)

        sig_page, sig = _scan_order_signal(context, order_page, relaxed=False)
        if sig:
            shot(sig_page or order_page, "05_locked")
            _trace("confirm", result="ok", signal=sig,
                   page_url=_page_url(sig_page or order_page),
                   elapsed_ms=_ms_since(confirm_started))
            print(f"[lock] 已锁票成功：{sig}。请到猫眼 App 内支付（15 分钟内）。")
            return

        shot(order_page, "05_order_confirm")
        found = _find_clickable_button(order_page, SUBMIT_ORDER_TEXTS, timeout=8.0)
        if not found:
            # 有些场次可能直接进支付页（无提交按钮），再确认一次。
            _wait_networkidle(order_page, timeout=3000)
            sig_page, sig = _scan_order_signal(context, order_page, relaxed=True)
            if sig:
                shot(sig_page or order_page, "05_locked")
                _trace("confirm", result="ok", signal=sig,
                       page_url=_page_url(sig_page or order_page),
                       elapsed_ms=_ms_since(confirm_started))
                print(f"[lock] 已锁票成功：{sig}。请到猫眼 App 内支付（15 分钟内）。")
                return
            _mark_unverified(
                f"已点击确认选座并进入订单页（{_page_url(order_page)[:100]}），"
                "但未找到可点击的「提交订单」按钮，未确认到订单",
                order_page)

        print(f"[lock] 订单确认页：点击「{found['text']}」...")
        pre_submit_text = _page_text(order_page)
        try:
            _click_found_button(order_page, found)
        except Exception as e:
            _mark_unverified(
                f"点击「{found['text']}」时出错，未确认到订单: {e!r}", order_page)

        final_deadline = time.time() + 20.0
        while time.time() < final_deadline:
            sig_page, sig = _scan_order_signal(context, order_page, relaxed=True)
            if sig:
                shot(sig_page or order_page, "05_locked")
                _trace("confirm", result="ok", signal=sig,
                       page_url=_page_url(sig_page or order_page),
                       elapsed_ms=_ms_since(confirm_started))
                print(f"[lock] 已锁票成功：{sig}。请到猫眼 App 内支付（15 分钟内）。")
                return
            rej = _detect_seat_rejection(order_page, pre_submit_text)
            if rej:
                print(f"[lock] 提交订单页提示座位不可售（{rej}），准备换下一批")
                raise SeatsTakenError(f"提交订单被拒：座位已被抢/不可售（{rej}）")
            time.sleep(0.2)
        _mark_unverified(
            "已点击确认选座并尝试提交订单，但未检测到订单号/支付倒计时/支付页，"
            "未确认到订单",
            order_page)
    except SeatsTakenError as e:
        _trace("confirm", result="seats_taken", reason=str(e),
               elapsed_ms=_ms_since(confirm_started))
        raise
    except OrderUnverifiedError:
        raise
    except Exception as e:
        msg = f"已点击确认选座，未确认到订单（后续校验异常: {e!r}）"
        try:
            shot(page, "05_order_unverified")
        except Exception:
            pass
        _trace("confirm", result="unverified", reason=msg,
               elapsed_ms=_ms_since(confirm_started))
        print(f"[lock] 未确认订单：{msg}")
        raise OrderUnverifiedError(msg) from e


# ----------------- CLI -----------------

def main():
    p = argparse.ArgumentParser(
        description="猫眼网页版锁票 PoC（dry-run 默认只截图不真锁）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 第一次跑：登录 + 导航到影院 + 截图（不需要任何选座参数）
  uv run python booker.py --cinema-id 37534

  # 完整流程：自动选座，停在确认锁票前
  uv run python booker.py --cinema-id 37534 --xseats-url "https://www.maoyan.com/xseats/{show_id}?movieId=...&cinemaId=..." \\
      --auto-seat middle

  # 指定座位
  uv run python booker.py --cinema-id 37534 --xseats-url "https://www.maoyan.com/xseats/{show_id}?movieId=...&cinemaId=..." \\
      --show-time "19:30" --seat "5排6座" --seat "5排7座"

  # 真锁（请先 dry-run 截图核对）
  uv run python booker.py --cinema-id 37534 --xseats-url "https://www.maoyan.com/xseats/{show_id}?movieId=...&cinemaId=..." \\
      --show-time "19:30" --seat "5排6座" --confirm

  # 时间范围：8月27日 15:00-19:00 内逐场比最优座位，锁最好的那场
  uv run python booker.py --cinema-id 37534 --movie-id 1545360 \\
      --show-date "8月27日" --show-time-range "15:00-19:00" --num-seats 2
        """,
    )
    p.add_argument("--headless", action="store_true", help="无头模式（首次登录必须 headed）")
    p.add_argument("--preflight", action="store_true",
                   help="只做锁票预检（登录态 / 风控页 / 影院页 smoke），不选座、不锁票")
    p.add_argument("--login-timeout", type=int, default=300,
                   help="预检或登录时等待扫码 / 滑块验证的秒数（默认 300）")
    p.add_argument("--cinema-id", help="影院 ID（来自 URL /films/cinema/{id}）；预检模式可省略")
    p.add_argument("--movie-id", help="电影 ID")
    p.add_argument("--show-id", help="场次 ID（如果知道）")
    p.add_argument("--show-time", help="场次时间字符串，如 '19:30'，用于匹配按钮（与 --show-time-range 互斥）")
    p.add_argument("--show-time-range",
                   help="场次时间范围 'HH:MM-HH:MM'，如 '15:00-19:00'（当日）。"
                        "范围内每场加载选座图评估最优座位，锁最好的那场；"
                        "--confirm 时失败顺延下一名。与 --show-time / --show-id 互斥")
    p.add_argument("--imax-only", action="store_true",
                   help="（配 --show-time-range）只订 IMAX 厅：范围内非 IMAX 场次"
                        "直接跳过不用评估最佳座位；没有 IMAX 场次则报错。"
                        "仅范围模式有效")
    p.add_argument("--show-date", default=None,
                   help="场次日期 'YYYY-MM-DD' 或 '今天'/'明天'/'后天'。"
                        "限定 --show-time 只在该日期内匹配（避免同日同时段跨天误匹配）")
    p.add_argument("--xseats-url",
                   help="直接跳到选座页 URL（跳过场次列表点击）。"
                        "形如 https://www.maoyan.com/xseats/{show_id}?movieId=...&cinemaId=...")
    p.add_argument("--debug-dom", action="store_true",
                   help="debug 模式：进入选座页后打印座位元素 DOM 详情")
    p.add_argument("--seat", action="append",
                   help="座位 'X排Y座'（X 是行 ID，如 A / 6；Y 是数字），可多次指定")
    p.add_argument("--auto-seat", choices=["first", "middle", "best", "manual"], default="manual",
                   help="自动选座策略：first/middle/best=旧版快速；manual=用新版智能算法（推荐）")
    p.add_argument("--num-seats", type=int, default=2,
                   help="票数（1-6），新版算法下生效")
    p.add_argument("--force-consecutive", action="store_true", default=True,
                   help="新版算法强制 N 张票相邻（默认开）。去 --no-force-consecutive 关掉")
    p.add_argument("--no-force-consecutive", dest="force_consecutive",
                   action="store_false",
                   help="新版算法下允许 N 张票不挨着（各自挑最好）")
    p.add_argument("--row-preference",
                   default=None,
                   help=f"行偏好字符串，从优到劣用逗号分隔。"
                        f"默认 None（自动按影厅排数计算）。"
                        f"硬编码示例: {DEFAULT_ROW_PREFERENCE}")
    p.add_argument("--auto-row-preference", dest="auto_row_preference",
                   action="store_true", default=True,
                   help="按 DOM 实际排数动态算行偏好（默认开）。"
                        "传 --no-auto-row-preference 关掉，用 --row-preference 字面值")
    p.add_argument("--no-auto-row-preference", dest="auto_row_preference",
                   action="store_false",
                   help="用 --row-preference 字面值，不自动算")
    p.add_argument("--center-col", type=float, default=None,
                   help="中心列号（默认从 DOM 自动检测。不同影院/影厅中心不同）")
    p.add_argument("--user-data-dir", default=str(USER_DATA_DIR),
                   help="Playwright persistent context 路径（cookie 持久化）")
    p.add_argument("--confirm", action="store_true",
                   help="真点确认锁票（高风险！默认 dry-run）")
    args = p.parse_args()

    if args.show_time_range and args.show_time:
        p.error("--show-time-range 与 --show-time 互斥，只能二选一")
    if args.show_time_range and args.show_id:
        p.error("--show-time-range 与 --show-id 互斥，只能二选一")
    if args.show_time_range and args.xseats_url:
        p.error("--show-time-range 与 --xseats-url 互斥，只能二选一")
    if args.imax_only and not args.show_time_range:
        p.error("--imax-only 只对时间范围模式（--show-time-range）生效")
    if not args.preflight and not args.cinema_id:
        p.error("--cinema-id 为必填（预检模式可省略）")

    SCREENSHOT_DIR.mkdir(exist_ok=True)
    print(f"[cfg] user_data_dir = {args.user_data_dir}")
    print(f"[cfg] headless      = {args.headless}")
    print(f"[cfg] confirm       = {args.confirm}")
    print(f"[cfg] screenshots   = {SCREENSHOT_DIR}")

    with sync_playwright() as p:
        # 关键：launch_persistent_context 让 cookie / session 持久化
        context: BrowserContext = p.chromium.launch_persistent_context(
            user_data_dir=args.user_data_dir,
            headless=args.headless,
            viewport={"width": 1280, "height": 800},
            locale="zh-CN",
        )
        # persistent context 默认有一个 page
        page = context.pages[0] if context.pages else context.new_page()

        try:
            # 0. 预检模式：只检查前置条件，不选座
            if args.preflight:
                ok = run_preflight(page, args)
                sys.exit(0 if ok else 1)

            # 1. 登录态检查 — 登录态用 cookie 判断，先给页面一点渲染时间即可
            page.goto(MAOYAN_BASE, wait_until="domcontentloaded")
            _wait_networkidle(page, timeout=5000)
            if not is_logged_in(page):
                if args.headless:
                    print("[!] 未登录且无头模式无法扫码。请去掉 --headless 再跑一次。")
                    sys.exit(2)
                wait_for_login(page)

            # 1.1 风控 / 身份核验页：cookie 仍在但页面已被拦截，继续走会误报「0 场」。
            challenge = detect_challenge(page)
            if challenge:
                print(f"[!] 检测到美团风控 / 身份核验页：{challenge}")
                if args.headless:
                    print("[!] 无头模式无法完成滑块验证。请改为 headed 或先在面板点「检测」。")
                    print("[ERROR] 流程异常: 检测到美团风控 / 身份核验页（headless 无法验证）")
                    sys.exit(3)
                print("[!] 请在浏览器中完成滑块 / 身份核验…")
                if not wait_for_challenge_clear(page, 300):
                    print("[!] 风控验证未通过，退出。")
                    print("[ERROR] 流程异常: 美团风控 / 身份核验验证未通过")
                    sys.exit(3)
                page.goto(MAOYAN_BASE, wait_until="domcontentloaded")
                _wait_networkidle(page, timeout=5000)

            # 1.5 直接 xseats 路径：跳过场次列表点击
            if args.xseats_url:
                print(f"[nav] 直接进入选座页: {args.xseats_url}")
                page.goto(args.xseats_url, wait_until="domcontentloaded")
                _wait_networkidle(page, timeout=5000)
                shot(page, "02_xseats")
            else:
                # 2. 导航到目标影院
                navigate_to_cinema(page, args.cinema_id)

                # 3. 仅探索模式：没指定 movie/show/range 就优雅退出
                if not (args.movie_id or args.show_id or args.show_time
                        or args.show_time_range):
                    print()
                    print("=" * 60)
                    print("  探索模式：未指定 --movie-id / --show-time / --show-time-range，停在影院页。")
                    print(f"  看截图: {SCREENSHOT_DIR}/01_cinema.png")
                    print("  下一步：用浏览器手动点开想测试的场次，记下：")
                    print("    - 选座页 URL（用于 --xseats-url 直接跳转）")
                    print("    - 或者场次时间（用于 --show-time 通过列表点击）")
                    print("=" * 60)
                    return

                # 4. 选电影（best-effort — cinema 页可能已经显示该电影的场次，直接 showtime 即可）
                if args.movie_id:
                    try:
                        click_movie(page, args.movie_id)
                    except RuntimeError as e:
                        print(f"[!] click_movie 跳过: {e}")
                        print("[!] cinema 页可能已直接展示该电影的场次列表，"
                              "继续往下走到 click_showtime")

                # 5. 选场次：
                #    范围模式走独立流程（切日期 tab → 枚举 → 评估排行 → 锁最
                #    好的），单场模式走原 click_showtime 路径（不动原有行为）
                if args.show_time_range:
                    run_range_mode(page, args)
                    return
                click_showtime(page, args.show_id, args.show_time,
                               target_date=args.show_date,
                               movie_id=args.movie_id)

            # 6. 等选座图
            wait_seat_map(page)

            # 7. debug mode: 打印座位 DOM 详情（不进选座）
            if args.debug_dom:
                dump_seat_dom(page)
                return

            # 8. 选座位
            row_pref = (
                [r.strip() for r in args.row_preference.split(",") if r.strip()]
                if args.row_preference else None
            )
            select_seats(page, args.seat, args.auto_seat,
                         num_seats=args.num_seats,
                         force_consecutive=args.force_consecutive,
                         row_preference=row_pref,
                         center_col=args.center_col,
                         auto_row_preference=args.auto_row_preference)

            # 9. dry-run 停点 or 真锁
            if args.confirm:
                try:
                    click_confirm(page)
                except OrderUnverifiedError:
                    # 已在 click_confirm 内打印 `[lock] 未确认订单：...` 并截图；
                    # 这里静默收尾，避免再被外层当成 `[ERROR] 流程异常`。
                    pass
            else:
                stop_before_confirm(page)
        except Exception as e:
            # 之前 finally 吞异常，用户看到 '流程结束' 不知道为啥。
            # 现在打出来 + 截图当前状态，最后再走 finally 让用户关浏览器。
            print()
            print("=" * 60)
            print(f"  [ERROR] 流程异常: {type(e).__name__}")
            print(f"  {e}")
            print("=" * 60)
            traceback.print_exc()
            try:
                shot(page, "99_error")
            except Exception:
                pass
            print(f"\n  当前状态截图: {SCREENSHOT_DIR}/99_error.png")
            print("  截图里能看到 DOM 结构 / selector 是否对得上。")
        finally:
            if args.preflight:
                # 预检是自动化调用：立即关闭浏览器，不等待回车。
                context.close()
            else:
                # 保持浏览器打开，方便用户继续在浏览器里手动操作（看截图/试选座）
                # 外层 sync_playwright() 退出时会关浏览器，所以这里阻塞住等用户决定
                print()
                print("=" * 60)
                print(f"  流程结束。浏览器保持打开。")
                print(f"  截图在: {SCREENSHOT_DIR}/")
                print(f"  在浏览器里手动操作完后回到这里按 回车 关闭浏览器。")
                print(f"  或按 Ctrl+C 强制退出。")
                print("=" * 60)
                try:
                    input(">>> 按回车关闭浏览器: ")
                except EOFError:
                    # stdin 不可用（pipe / Claude Code / ticket-tracker 锁票驱动等）：
                    # 选好的座位结果已经由 stdout marker（`[seat] 手动选中:` / `[seat] 选中:`）
                    # 实时 flush 出去了，外部立刻出通知，无需再留浏览器，直接收尾。
                    pass
                context.close()


if __name__ == "__main__":
    main()