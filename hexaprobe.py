#!/usr/bin/env python3
"""HEXA PROBE — CardputerZero で「なんでも覗く」ツール (v0.1)

ハニカムのホームから 6 つの覗き窓を選ぶ:
  1 SERIAL  USB シリアル / Grove UART のモニター (速度切替・HEX 表示・ESP32 リセット)
  2 BLE     周りの Bluetooth LE 機器 (電波の強さ・名前・メーカー)
  3 NFC     RC-S380 でカード/タグの中身 (種類・ID・NDEF・ダンプ)
  4 MIDI    USB MIDI / Grove UART (Unit MIDI) の MIDI メッセージ
  5 I2C     I2C バスのスキャン。B で「本体」を記録すると、挿した Unit が NEW で光る
  6 IR      赤外線リモコンの信号 (NEC / 家製協 / SONY)
どの画面でも L = ログ記録 (~/hexaprobe-logs)、ESC = 戻る

キー: 方向 = F(↑) X(↓) Z(←) C(→) / 1〜6 = 直接選ぶ / ENTER = 開く / ESC = 戻る・終了
usage:
  hexaprobe            # 通常起動 (ランチャーのアイコンと同じ)
  hexaprobe --probe    # 各機能の準備状況を表示して終了
  hexaprobe --sim OUT  # PC 用: 偽のデータで全画面を PNG に保存
"""
import argparse
import collections
import fcntl
import glob
import json
import math
import os
import select
import signal
import struct
import sys
import threading
import time

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hp_backends as B  # noqa: E402

VERSION = "0.2.15"
LCD_W, LCD_H = 320, 170
TOP_H, BOT_H = 18, 16
BY0, BY1 = TOP_H + 2, LCD_H - BOT_H - 2          # 本文の上下
BG, FG, SUB = (14, 16, 22), (235, 238, 245), (150, 158, 175)
ACC = (176, 132, 255)                     # HEXA PROBE の強調色 (CLIP=緑 / POWER=青 / MATRIX=琥珀 / MIDI=ピンク)
ACC_DIM = (40, 30, 64)
WARN = (255, 150, 60)
REC = (255, 70, 90)
OK = (90, 220, 130)                         # つながっている
NA = (70, 76, 90)
YEL = (255, 214, 90)
CYAN = (90, 220, 240)
LOGDIR = os.path.expanduser("~/hexaprobe-logs")
CFGDIR = os.path.expanduser("~/.config/hexaprobe")
DEBUG_FLAG = os.path.join(CFGDIR, "debug")       # これがあれば起動時からデバッグ (生ログ) ON
APPDIR = os.path.dirname(os.path.abspath(__file__))

MODS = [  # key, 六角形の名前, 説明
    ("serial", "SERIAL", "USBシリアル・Grove UART"),
    ("ble", "BLE", "周りの BLE 機器を探す"),
    ("nfc", "NFC", "カード・タグの中身を読む"),
    ("midi", "MIDI", "MIDI メッセージを見る"),
    ("i2c", "I2C", "I2C バスに何がいるか探す"),
    ("ir", "IR", "赤外線リモコンの信号を読む"),
    ("test", "TEST", "導通チェック (G22 ⇔ GND)"),
]

# ================================================================ keys (HEXA CLIP / POWER と同じ)
EVIOCGRAB = 0x40044590
EV_FMT = "llHHi"
EV_SIZE = struct.calcsize(EV_FMT)
K_ESC, K_BS, K_TAB, K_ENTER, K_SPACE = 1, 14, 15, 28, 57
K_UP, K_LEFT, K_RIGHT, K_DOWN = 103, 105, 106, 108
DIGITS = {2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0"}
LETTERS = {33: "f", 45: "x", 44: "z", 46: "c", 19: "r", 16: "q", 31: "s", 38: "l", 35: "h", 48: "b",
           34: "g", 20: "t", 18: "e", 32: "d", 30: "a", 17: "w", 21: "y", 22: "u", 23: "i", 24: "o",
           25: "p", 36: "j", 37: "k", 47: "v", 49: "n", 50: "m"}
SYMBOLS = {12: "-", 52: ".", 13: "="}
K_SHIFT = (42, 54)
ACTIONS = {K_UP: "UP", K_DOWN: "DOWN", K_LEFT: "LEFT", K_RIGHT: "RIGHT", K_TAB: "TAB",
           K_ENTER: "ENTER", K_ESC: "ESC", K_BS: "BS", K_SPACE: "SPACE"}
LETTER_NAV = {"f": "UP", "x": "DOWN", "z": "LEFT", "c": "RIGHT"}


class Keys:
    def __init__(self, dev):
        self.fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(self.fd, EVIOCGRAB, 1)
        except OSError as e:
            os.close(self.fd)
            if e.errno == 16:
                raise SystemExit("キーボードが使用中です (ほかのアプリが起動中)")
            raise

    text_mode = False               # 名前の入力中: f/x/z/c も文字として返す
    shift = False

    def _raw(self, timeout):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return []
        try:
            data = os.read(self.fd, EV_SIZE * 64)
        except BlockingIOError:
            return []
        out = []
        for i in range(0, len(data) - EV_SIZE + 1, EV_SIZE):
            _, _, etype, code, value = struct.unpack(EV_FMT, data[i:i + EV_SIZE])
            if etype != 1:
                continue
            if code in K_SHIFT:
                self.shift = value != 0
            elif value in (1, 2):                     # 押した + 押しっぱなし (スクロール用)
                out.append(code)
        return out

    def poll(self, timeout=0.0):
        ev = []
        for code in self._raw(timeout):
            if code in ACTIONS:
                ev.append(("ACT", ACTIONS[code]))
            elif code in DIGITS:
                ev.append(("CHAR", DIGITS[code]))
            elif code in SYMBOLS and self.text_mode:
                ch = SYMBOLS[code]
                ev.append(("CHAR", {"-": "_"}.get(ch, ch) if self.shift else ch))
            elif code in LETTERS:
                ch = LETTERS[code]
                if self.text_mode:
                    ev.append(("CHAR", ch.upper() if self.shift else ch))
                else:
                    ev.append(("ACT", LETTER_NAV[ch]) if ch in LETTER_NAV else ("CHAR", ch))
        return ev

    def flush(self, sec=0.4):
        end = time.time() + sec
        while time.time() < end:
            self._raw(0.05)

    def close(self):
        try:
            fcntl.ioctl(self.fd, EVIOCGRAB, 0)
        finally:
            os.close(self.fd)


def find_keyboard():
    name = None
    for line in open("/proc/bus/input/devices"):
        if line.startswith("N: Name="):
            name = line.strip().split("=", 1)[1].strip('"')
        elif line.startswith("H: Handlers=") and name and "tca8418" in name:
            for h in line.split("=", 1)[1].split():
                if h.startswith("event"):
                    return "/dev/input/" + h
    raise RuntimeError("keyboard (tca8418) not found")


# ================================================================ display
class FrameBuffer:
    def __init__(self, dev="/dev/fb0"):
        import numpy as np
        self.np = np
        base = f"/sys/class/graphics/{os.path.basename(dev)}"
        self.bpp = int(open(f"{base}/bits_per_pixel").read())
        try:
            self.stride = int(open(f"{base}/stride").read())
        except OSError:
            self.stride = LCD_W * self.bpp // 8
        self.f = open(dev, "r+b", buffering=0)

    def show(self, img):
        np = self.np
        a = np.asarray(img.convert("RGB"), dtype=np.uint16)
        if self.bpp == 16:
            buf = (((a[..., 0] >> 3) << 11) | ((a[..., 1] >> 2) << 5) | (a[..., 2] >> 3)).astype("<u2")
        else:
            buf = np.zeros((LCD_H, LCD_W, 4), np.uint8)
            buf[..., 0], buf[..., 1], buf[..., 2], buf[..., 3] = a[..., 2], a[..., 1], a[..., 0], 255
        row = LCD_W * self.bpp // 8
        raw = buf.tobytes()
        if self.stride == row:
            self.f.seek(0)
            self.f.write(raw)
        else:
            for y in range(LCD_H):
                self.f.seek(y * self.stride)
                self.f.write(raw[y * row:(y + 1) * row])

    def clear(self):
        self.show(Image.new("RGB", (LCD_W, LCD_H)))


JP_TEST = "、。あいかがきくけこさしすせそただちつてでとなにのはまみむめもやよらりるれろわをんアイエオカキクケコサシスセソタチッツテトドナニネノハバパビフブプベボマミムメモラリルレロワンー・受信送記録停止消去戻速度選本体電源設定見通信読書込可不明方式検査個台系統未有効再起動探中光挿近強弱名前空気温湿度距離圧"
_FONT_FILE = {}


def font_covers(font, text=JP_TEST):
    try:
        nd = font.getmask("\U0010FFFD")
        nd_key = (nd.size, bytes(nd))
        for ch in text:
            m = font.getmask(ch)
            if m.getbbox() is None or (m.size, bytes(m)) == nd_key:
                return False
        return True
    except Exception:
        return False


def font_candidates():
    cands = []
    for p in ["/usr/share/APPLaunch/**/*.tt[fc]", "/usr/share/APPLaunch/**/*.otf",
              "/usr/share/fonts/**/*CJK*", "/usr/share/fonts/**/*[Ii][Pp][Aa]*",
              "/usr/share/fonts/**/*[Jj][Pp]*", "/usr/share/fonts/**/*wqy*",
              "/usr/share/fonts/**/*Droid*Fallback*"]:
        cands += glob.glob(p, recursive=True)
    return sorted(set(cands))


def find_font(size, bold=False):
    f = _FONT_FILE.get(bold)
    if f:
        return ImageFont.truetype(f, size)

    def rank(f):
        n = os.path.basename(f).lower()
        if "serif" in n or "mono" in n:
            return 50
        order = (["bold", "85", "heavy", "75", "black", "medium", "65", "regular", "55", "light", "thin"]
                 if bold else ["medium", "65", "regular", "55", "bold", "75", "black", "light", "thin"])
        for i, w in enumerate(order):
            if w in n:
                return i
        return 5
    for f in sorted(font_candidates(), key=rank):
        try:
            font = ImageFont.truetype(f, size)
        except Exception:
            continue
        if font_covers(font):
            _FONT_FILE[bold] = f
            return font
    return ImageFont.load_default()


def find_mono(size):
    for p in ["/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
              *glob.glob("/usr/share/fonts/**/*Mono*.ttf", recursive=True)]:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    return find_font(size)


def hexpts(cx, cy, r, rot=30):
    return [(cx + r * math.cos(math.radians(60 * i + rot)),
             cy + r * math.sin(math.radians(60 * i + rot))) for i in range(6)]


def honeycomb_bg():
    img = Image.new("RGB", (LCD_W, LCD_H), BG)
    d = ImageDraw.Draw(img)
    for row in range(-1, 8):
        for col in range(-1, 12):
            d.polygon(hexpts(col * 30 + (15 if row % 2 else 0), 20 + row * 26, 17), outline=(20, 24, 34))
    return img


def glow_hex(img, cx, cy, r, col):
    g = Image.new("RGB", img.size, (0, 0, 0))
    pts = hexpts(cx, cy, r)
    ImageDraw.Draw(g).line(pts + [pts[0]], fill=col, width=6)
    g = g.filter(ImageFilter.GaussianBlur(3))
    img.paste(ImageChops.lighter(img, g))
    ImageDraw.Draw(img).line(pts + [pts[0]], fill=col, width=2)


def ago(t):
    s = time.time() - t
    return f"{s:.0f}秒前" if s < 60 else f"{s / 60:.0f}分前"


# ================================================================ 落ちた時の記録
def safe_repr(v, n=400):
    try:
        r = repr(v)
    except Exception as e:
        r = f"<repr 失敗 {type(v).__name__}: {e}>"
    return r if len(r) <= n else r[:n] + f"…(+{len(r) - n})"


def crash_report(phase, view, e):
    """traceback + 落ちた所の変数 (repr) + 画面の状態。app.log と crash-*.log に残す"""
    import traceback
    name = view.name if view else "HOME"
    out = [f"=== HEXA PROBE {VERSION} crash {time.strftime('%F %T')} phase={phase} view={name}",
           "".join(traceback.format_exception(type(e), e, e.__traceback__)).rstrip()]
    frames, tb = [], e.__traceback__
    while tb:
        frames.append((tb.tb_frame, tb.tb_lineno))
        tb = tb.tb_next
    shown = 0
    for fr, line in reversed(frames):                 # 落ちた所から外側へ、自分のコードだけ
        if not fr.f_code.co_filename.startswith(APPDIR) or shown >= 3:
            continue
        shown += 1
        out.append(f"--- locals {fr.f_code.co_name} ({os.path.basename(fr.f_code.co_filename)}:{line})")
        for k, v in fr.f_locals.items():
            if k in ("self", "app", "d", "img") or k.startswith("__"):
                continue
            out.append(f"  {k} = {safe_repr(v, 1000)}")
    if view is not None:
        out.append("--- view state")
        for k, v in vars(view).items():
            if isinstance(v, (str, int, float, bool, type(None), tuple, list, dict, set)):
                out.append(f"  {k} = {safe_repr(v, 3000)}")
            elif isinstance(v, LogBox):
                out.append(f"  {k}: 最後の行 = {safe_repr([t for t, _ in list(v.lines)[-5:]], 600)}")
    return "\n".join(out)


# ================================================================ 部品
class LogBox:
    """流れるログ。back=0 で最新を表示、hold で止める (止めている間も裏では貯まる)"""

    def __init__(self, maxlen=800):
        self.lines = collections.deque(maxlen=maxlen)
        self.back = 0
        self.hold = False

    def add(self, text, col=FG, cols=51):
        parts = []
        while True:
            w, cut = 0, len(text)
            for i, ch in enumerate(text):
                w += 2 if ord(ch) > 0x2E7F else 1
                if w > cols:
                    cut = i
                    break
            parts.append(text[:cut])
            text = text[cut:]
            if not text:
                break
            text = "  " + text
        for p in parts:
            full = len(self.lines) == self.lines.maxlen
            self.lines.append((p, col))
            if (self.back or self.hold) and not full:
                self.back += 1

    def clear(self):
        self.lines.clear()
        self.back = 0

    def scroll(self, n):
        self.back = max(0, min(max(0, len(self.lines) - 1), self.back + n))

    def toggle_hold(self):
        self.hold = not self.hold
        if not self.hold:
            self.back = 0
        return self.hold

    def draw(self, app, d, x0, y0, x1, y1, lh=12):
        rows = max(1, (y1 - y0) // lh)
        end = len(self.lines) - self.back
        start = max(0, end - rows)
        lines = list(self.lines)[start:end]
        for i, (t, c) in enumerate(lines):
            app.mtext(d, (x0, y0 + i * lh), t, c)
        if self.back or self.hold:
            tag = ("止め中 " if self.hold else "") + (f"↑{self.back}" if self.back else "")
            w = app.font_t.getlength(tag) + 8
            d.rounded_rectangle((x1 - w, y0, x1, y0 + 13), 4, fill=(60, 40, 20))
            d.text((x1 - w + 4, y0), tag, fill=WARN, font=app.font_t)


class Picker:
    def __init__(self):
        self.items, self.sel = [], 0

    def set(self, items):
        self.items = items
        self.sel = min(self.sel, max(0, len(items) - 1))

    def move(self, n):
        if self.items:
            self.sel = (self.sel + n) % len(self.items)

    def cur(self):
        return self.items[self.sel] if self.items else None

    def draw(self, app, d, y0, empty):
        if not self.items:
            for i, t in enumerate(empty):
                d.text((10, y0 + 6 + i * 16), t, fill=SUB if i else FG, font=app.font_s)
            return
        rh = 30
        first = max(0, self.sel - 3)
        for i, (name, sub, _) in enumerate(self.items[first:first + 4]):
            k = first + i
            y = y0 + i * rh
            on = k == self.sel
            d.rounded_rectangle((4, y, LCD_W - 4, y + rh - 3), 5, fill=ACC_DIM if on else (18, 21, 29),
                                outline=ACC if on else (40, 46, 60), width=2 if on else 1)
            d.text((12, y + 1), name, fill=FG, font=app.font_bs)
            app.fit(d, (12, y + 14), sub, LCD_W - 24, app.font_t, SUB)


# ================================================================ 画面の基本
class View:
    key = ""
    name = ""
    y0 = BY0                         # 本文の上端 (接続の帯がある時は帯の下)

    def __init__(self, app):
        self.app = app
        self.rec = None
        self.broken = None          # 落ちた時の (メッセージ, 保存先)
        self.errors = {}            # tick のエラー: 文 → 回数

    def enter(self):
        pass

    def leave(self):
        self.stop_rec()

    def tick(self):
        return False

    def on_key(self, kind, val):
        return None

    def draw(self, img, d):
        pass

    def status(self):
        return ""

    def link(self):
        """接続の帯: (向き, 色, 文字, 点灯) か None。向き = "IN" (受けるだけ) / "IN/OUT" (問い合わせて読む)"""
        return None

    def snapshot(self):
        """記録を始めた時点で画面に出ている物 (L の前に見つかった分もﾛｸﾞに残す)"""
        return []

    def help(self):
        return "ESC:戻る"

    # ---- ログ記録 (L)
    def toggle_rec(self):
        if self.rec:
            self.stop_rec()
            self.app.say("記録を止めました")
            return
        os.makedirs(LOGDIR, exist_ok=True)
        path = os.path.join(LOGDIR, f"{self.key}-{time.strftime('%Y%m%d-%H%M%S')}.log")
        self.rec = open(path, "a", encoding="utf-8", errors="replace")
        self.rec.write(f"# HEXA PROBE {VERSION} {self.name} {self.status()}\n")
        try:
            snap = self.snapshot()
        except Exception as e:                   # 記録は止めない
            snap = [f"(開始時点の一覧を書けません: {safe_repr(e)})"]
        for line in snap:
            self.rec.write(f"# {line}\n")
        self.rec.flush()
        self.app.say("記録中: " + path.replace(os.path.expanduser("~"), "~"), 3)

    def log(self, text):
        if self.rec:
            t = time.time()
            self.rec.write(time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d} {text}\n")
            self.rec.flush()

    def stop_rec(self):
        if self.rec:
            self.rec.close()
            self.rec = None


# ================================================================ 1 SERIAL
BAUDS = [115200, 230400, 460800, 921600, 9600, 19200, 38400, 57600, 74880, 31250]


class SerialView(View):
    key, name = "serial", "SERIAL"

    def __init__(self, app):
        super().__init__(app)
        self.pick = Picker()
        self.reader = None
        self.box = LogBox()
        self.baud = 115200
        self.hexmode = False
        self.partial = b""
        self.hexrow = b""
        self.last_rx = 0.0
        self.nbytes = 0
        self.rate = collections.deque(maxlen=50)
        self.port = None
        self.path = None
        self.lost = 0.0          # 切断された時刻 (0 = 切断していない)。同じ口が戻ったらつなぎ直す
        self.retry = 0.0
        self.opened = 0.0        # 開いた時刻 (接続表示用)
        self.got_any = False     # 開いてから1ﾊﾞｲﾄでも来たか
        self.zero_warn = False   # 00 ばかり (Grove の 5V OFF など)
        self.gave_up = False     # 30秒待っても戻らなかった

    def enter(self):
        self.pick.set(B.list_serial_ports())

    def leave(self):
        self.close()
        super().leave()

    def open(self, item):
        name, _, path = item
        try:
            self.reader = self.app.backend("SerialReader")(path, self.baud).start()
        except OSError as e:
            self.app.say(f"開けません: {e.strerror or e}", 4)
            return
        self.port, self.path, self.lost = name, path, 0.0
        self.opened, self.got_any, self.zero_warn, self.gave_up = time.time(), False, False, False
        self.box.clear()
        self.nbytes = 0
        self.partial = self.hexrow = b""
        self.box.add(f"--- {name} {self.baud}bps ---", ACC)
        self.log(f"open {name} {path} {self.baud}")

    def close(self):
        if self.reader:
            self.reader.stop()
            self.reader = None
            self.log("close")

    def feed(self, data, now):
        self.got_any = True
        self.nbytes += len(data)
        self.rate.append((now, len(data)))
        self.last_rx = now
        if self.hexmode:
            self.hexrow += data
            while len(self.hexrow) >= 8:
                self.emit_hex(self.hexrow[:8])
                self.hexrow = self.hexrow[8:]
            return
        self.partial += data
        while b"\n" in self.partial:
            line, self.partial = self.partial.split(b"\n", 1)
            self.emit_text(line)
        if len(self.partial) > 400:
            self.emit_text(self.partial)
            self.partial = b""

    def emit_text(self, raw):
        t = raw.decode("utf-8", "replace").replace("\r", "")
        t = "".join(ch if ch.isprintable() else "." for ch in t)
        low = t.lower()
        col = REC if ("error" in low or "fail" in low or "panic" in low or "guru" in low) else \
            WARN if "warn" in low else FG
        self.box.add(t, col)
        self.log(t)

    def emit_hex(self, raw):
        hx = " ".join(f"{b:02X}" for b in raw)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in raw)
        self.box.add(f"{hx:<24}  {asc}", CYAN)
        self.log(hx)

    def reconnect(self):
        """USB の口が抜けた (ESP32-S3 のﾘｾｯﾄ等) → 同じ名前で戻ってきたら開き直す。30秒まで待つ"""
        now = time.time()
        if now - self.lost > 30:
            self.lost = 0.0
            self.gave_up = True
            self.box.add("--- 戻ってきませんでした (ESC で選び直し) ---", REC)
            return True
        if now - self.retry < 0.4 or not self.path or self.app.sim or not os.path.exists(self.path):
            return False
        self.retry = now
        try:
            self.reader = self.app.backend("SerialReader")(self.path, self.baud).start()
        except OSError:
            return False
        self.lost = 0.0
        self.opened, self.got_any = time.time(), False
        self.box.add(f"--- つなぎ直しました {self.port} {self.baud}bps ---", ACC)
        self.log(f"reopen {self.path}")
        return True

    def link_state(self):
        """接続の様子を (色, 文字, 点灯) で。上の帯に出す"""
        now = time.time()
        if not self.reader:
            if self.lost:
                return REC, f"切断 — 戻るのを待っています {int(now - self.lost)}/30秒", False
            return REC, "切断 (ESC で選び直し)", False
        if self.path and not self.app.sim and not os.path.exists(self.path):
            return REC, "口が消えました", False
        if self.zero_warn and now - self.last_rx < 1.0:
            return WARN, "00 ばかり — 相手の電源 / Grove の 5V を確認", True
        if now - self.last_rx < 0.3:
            return OK, "受信中", True
        # Grove UART は口が常にあるので、相手がいるかは文字が来るまで分からない (USB は機器が挿さっている = 接続)
        grove = self.path == "/dev/serial0"
        head = "開いています" if grove else "つながっています"
        if not self.got_any:
            tail = "相手の有無は文字が来るまで不明" if grove else "まだ何も来ていません"
            return (SUB if grove else OK), f"{head} — {tail} {int(now - self.opened)}秒", False
        return OK, f"{head} — 無言 {int(now - self.last_rx)}秒", False

    def link(self):
        if not self.port:
            return None
        col, txt, lit = self.link_state()
        side = "黄 (RX) ← 相手の TX" if self.path == "/dev/serial0" else "相手 → CPZ"
        return "IN", col, f"{txt}   {side}" if col is not REC else txt, lit

    def tick(self):
        if not self.reader:
            return self.reconnect() if (self.port and self.lost) else False
        dirty = False
        for ev in self.reader.events():
            if ev[0] == "data":
                self.feed(ev[1], time.time())
                dirty = True
            elif ev[0] == "error":
                self.box.add("--- " + ev[1] + " (戻ったら自動でつなぎ直します) ---", REC)
                self.app.say(ev[1], 3)
                self.close()
                self.lost = time.time()
                return True
            elif ev[0] == "hint":
                self.box.add("--- " + ev[1] + " ---", REC)
                self.log("# " + ev[1])
                self.app.say(ev[1], 5)
                self.zero_warn = True
                dirty = True
        if time.time() - self.last_rx > 0.35:           # 改行の来ない行も出す
            if self.partial:
                self.emit_text(self.partial)
                self.partial = b""
                dirty = True
            if self.hexrow:
                self.emit_hex(self.hexrow)
                self.hexrow = b""
                dirty = True
        return dirty

    def bps(self):
        now = time.time()
        n = sum(b for t, b in self.rate if now - t < 2)
        return n / 2

    def status(self):
        if not self.port:
            return "ポートを選ぶ"
        r = self.bps()
        rt = f"{r / 1000:.1f}kB/s" if r >= 1000 else f"{r:.0f}B/s"
        return f"{self.port} {self.baud} {'HEX' if self.hexmode else 'TXT'} {rt}"

    def help(self):
        if not self.port:
            return "↑↓:選ぶ ENTER:開く R:探し直す ESC:戻る"
        return "B:速度 H:HEX R:ESP32リセット SPC:止める ↑↓:遡る BS:消去 L:記録"

    def on_key(self, kind, val):
        if not self.port:
            if val == "ESC":
                return "back"
            if val in ("UP", "LEFT"):
                self.pick.move(-1)
            elif val in ("DOWN", "RIGHT", "TAB"):
                self.pick.move(1)
            elif val == "r":
                self.enter()
                self.app.say(f"{len(self.pick.items)}個見つかりました")
            elif val == "ENTER" and self.pick.cur():
                self.open(self.pick.cur())
            return None
        if val == "ESC":
            self.close()
            self.port, self.lost = None, 0.0
            self.enter()
        elif val == "b":
            self.baud = BAUDS[(BAUDS.index(self.baud) + 1) % len(BAUDS)] if self.baud in BAUDS else BAUDS[0]
            try:
                if self.reader:
                    self.reader.set_baud(self.baud)
                self.box.add(f"--- {self.baud}bps ---", ACC)
                self.log(f"baud {self.baud}")
            except OSError as e:
                self.app.say(f"速度を変えられません: {e}", 3)
        elif val == "h":
            self.hexmode = not self.hexmode
            self.partial = self.hexrow = b""
            self.box.add(f"--- {'HEX' if self.hexmode else 'テキスト'} 表示 ---", ACC)
        elif val == "r" and self.reader:
            try:
                self.reader.reset_esp32()
                self.box.add("--- リセット (RTS) ---", ACC)
                self.log("reset")
            except OSError as e:
                self.app.say(f"リセットできません: {e}", 3)
        elif val == "SPACE":
            self.app.say("止めました (SPACE で再開)" if self.box.toggle_hold() else "再開")
        elif val == "UP":
            self.box.scroll(3)
        elif val == "DOWN":
            self.box.scroll(-3)
        elif val == "BS":
            self.box.clear()
        elif val == "l":
            self.toggle_rec()
        return None

    def draw(self, img, d):
        if not self.port:
            d.text((6, self.y0), "どのポートを見る?", fill=SUB, font=self.app.font_t)
            self.pick.draw(self.app, d, self.y0 + 14, ["シリアルポートが見つかりません",
                                                   "USB シリアル (ESP32 など) を挿して R",
                                                   "Grove UART は /dev/serial0 として出ます"])
            return
        self.box.draw(self.app, d, 4, self.y0, LCD_W - 4, BY1)


# ================================================================ 2 BLE
class BleView(View):
    key, name = "ble", "BLE"

    def link(self):
        if not self.worker:
            return "IN", REC, self.state or "止まっています", False
        lit = time.time() - self.worker.last_ev < 0.5
        if not self.devs:
            return "IN", SUB, f"スキャン中 — まだ何も見えていません   電波 → CPZ", lit
        return "IN", OK, f"スキャン中 {len(self.devs)}台   電波 → CPZ (受けるだけ)", lit

    def __init__(self, app):
        super().__init__(app)
        self.worker = None
        self.devs = {}
        self.order = []
        self.sel = 0
        self.detail = None
        self.state = ""

    def enter(self):
        has, on = B.bt_state() if not self.app.sim else (True, True)
        if not has or not on:
            self.state = "Bluetooth が OFF です (HEXA POWER の 1 で ON に)" if has else "Bluetooth が見つかりません"
            return
        self.worker = self.app.backend("BleScanner")().start()
        self.state = "準備中…"

    def leave(self):
        if self.worker:
            self.worker.stop()
            self.worker = None
        super().leave()

    def tick(self):
        if not self.worker:
            return False
        dirty = False
        for ev in self.worker.events():
            dirty = True
            if ev[0] == "status":
                self.state = ev[1]
            elif ev[0] == "error":
                self.state = ev[1]
                self.app.say(ev[1], 4)
            elif ev[0] == "dev":
                _, addr, field, val = ev
                dv = self.devs.get(addr)
                if dv is None:
                    if field == "del":
                        continue
                    dv = self.devs[addr] = {"addr": addr, "name": "", "rssi": None, "mfr": "", "svc": "",
                                            "uuid": [], "tx": "", "other": [], "first": time.time()}
                    self.log(f"NEW {addr} {val}")
                dv["last"] = time.time()
                if field == "name" and val and val != dv["name"]:
                    if dv["name"]:
                        self.log(f"NAME {addr} {val}")
                    dv["name"] = val
                elif field == "rssi":
                    dv["rssi"] = val
                elif field in ("mfr", "svc", "tx"):
                    dv[field] = val
                elif field == "uuid" and val not in dv["uuid"]:
                    dv["uuid"].append(val)
                elif field == "other" and val not in dv["other"]:
                    dv["other"] = (dv["other"] + [val])[-6:]
        if dirty and not getattr(self, "hold", False):
            self.resort()
        sec = int(time.time())                       # 「◯秒前」と古い機器の色を毎秒更新
        if sec != getattr(self, "_sec", 0):
            self._sec = sec
            dirty = True
        return dirty

    def resort(self):
        cur = self.order[self.sel] if self.order and self.sel < len(self.order) else None
        self.order = sorted(self.devs, key=lambda a: -(self.devs[a]["rssi"] if self.devs[a]["rssi"] is not None
                                                       else -999))
        if cur in self.order:
            self.sel = self.order.index(cur)

    def status(self):
        return f"{len(self.devs)}台  {self.state}"

    def snapshot(self):
        out = ["開始時点の機器 (強い順):"]
        for a in self.order:
            dv = self.devs[a]
            out.append(f"  {a}  rssi={dv['rssi']}  {dv['name'] or ''}  mfr={dv.get('mfr') or ''}")
        return out

    def help(self):
        if self.detail:
            return "ESC:一覧へ  L:記録"
        return "↑↓:選ぶ ENTER:詳しく SPC:並び固定 BS:消去 L:記録 ESC:戻る"

    def on_key(self, kind, val):
        if self.detail:
            if val in ("ESC", "ENTER"):
                self.detail = None
            elif val == "l":
                self.toggle_rec()
            return None
        if val == "ESC":
            return "back"
        if val == "UP" and self.order:
            self.sel = (self.sel - 1) % len(self.order)
        elif val == "DOWN" and self.order:
            self.sel = (self.sel + 1) % len(self.order)
        elif val == "ENTER" and self.order:
            self.detail = self.order[self.sel]
        elif val == "SPACE":
            self.hold = not getattr(self, "hold", False)
            self.app.say("並びを固定しました" if self.hold else "電波の強い順に並べます")
        elif val == "BS":
            self.devs.clear()
            self.order = []
            self.sel = 0
        elif val == "l":
            self.toggle_rec()
        return None

    def draw(self, img, d):
        app = self.app
        if not self.worker and not self.devs:
            d.text((10, self.y0 + 20), self.state, fill=WARN, font=app.font_s)
            return
        if self.detail:
            return self.draw_detail(d, self.devs.get(self.detail))
        if not self.order:
            d.text((10, self.y0 + 20), "探しています…", fill=SUB, font=app.font_s)
            return
        rh = 14
        rows = (BY1 - self.y0) // rh
        first = max(0, min(self.sel - rows // 2, len(self.order) - rows))
        now = time.time()
        for i, addr in enumerate(self.order[first:first + rows]):
            k = first + i
            dv = self.devs[addr]
            y = self.y0 + i * rh
            old = now - dv.get("last", now) > 20
            if k == self.sel:
                d.rectangle((2, y - 1, LCD_W - 3, y + rh - 2), fill=ACC_DIM)
            r = dv["rssi"]
            col = NA if old else FG
            app.mtext(d, (4, y), f"{r:4d}" if r is not None else "   ?", ACC if r and r > -60 else col)
            lv = 0 if r is None else 4 if r > -55 else 3 if r > -67 else 2 if r > -80 else 1
            for j in range(4):
                h = 3 + j * 2
                d.rectangle((32 + j * 4, y + 10 - h, 34 + j * 4, y + 10),
                            fill=(ACC if j < lv else (40, 44, 56)) if not old else (40, 44, 56))
            name = dv["name"] or "(名前なし)"
            app.fit(d, (52, y - 1), name, 128, app.font_t, col if dv["name"] else SUB)
            app.fit(d, (184, y - 1), B.vendor_name(dv["mfr"]), 62, app.font_t, YEL if not old else NA)
            app.mtext(d, (250, y), addr[-8:], SUB if not old else NA)

    def draw_detail(self, d, dv):
        app = self.app
        if not dv:
            return
        d.text((6, self.y0), dv["name"] or "(名前なし)", fill=ACC, font=app.font_bs)
        lines = [f"アドレス  {dv['addr']}",
                 f"電波      {dv['rssi']} dBm" + (f"   TxPower {dv['tx']}" if dv["tx"] else ""),
                 f"メーカー  {B.vendor_name(dv['mfr']) or '-'}  {dv['mfr']}",
                 f"見つけた  {ago(dv['first'])}   最後 {ago(dv.get('last', time.time()))}"]
        if dv["svc"]:
            lines.append(f"ServiceData {dv['svc']}")
        lines += [f"UUID {u}" for u in dv["uuid"][:3]]
        lines += dv["other"][:3]
        for i, t in enumerate(lines[:9]):
            app.fit(d, (6, self.y0 + 18 + i * 12), t, LCD_W - 12, app.font_t, FG if i < 4 else SUB)


# ================================================================ 3 NFC
class NfcView(View):
    key, name = "nfc", "NFC"

    def link(self):
        if not self.worker:
            return "IN/OUT", REC, self.state or "リーダーがありません (RC-S380 を挿す)", False
        if self.present:
            return "IN/OUT", OK, "カードあり — 読み取りました", True
        if "準備" in (self.state or ""):
            return "IN/OUT", SUB, "リーダー準備中…", False
        return "IN/OUT", OK, "リーダー OK — カード待ち   CPZ が電波を出して読む", False

    def __init__(self, app):
        super().__init__(app)
        self.worker = None
        self.hist = []
        self.sel = 0
        self.detail = None
        self.state = ""
        self.present = False

    def enter(self):
        rd = B.nfc_reader() if not self.app.sim else "RC-S380"
        if not rd:
            self.state = "リーダーがありません (RC-S380 を挿してね)"
            return
        self.worker = self.app.backend("NfcWorker")().start()
        self.state = f"{rd} を準備中…"

    def leave(self):
        if self.worker:
            self.worker.stop()
            self.worker = None
        super().leave()

    def tick(self):
        if not self.worker:
            return False
        dirty = False
        for ev in self.worker.events():
            dirty = True
            if ev[0] == "status":
                self.state = ev[1]
            elif ev[0] == "error":
                self.state = ev[1]
                self.app.say(ev[1], 4)
            elif ev[0] == "nfc":
                e = ev[1]
                if e.get("ev") == "ready":
                    self.state = "カードをかざしてね"
                elif e.get("ev") == "tag":
                    e["t"] = time.time()
                    self.hist.insert(0, e)
                    self.hist = self.hist[:50]
                    self.sel = 0
                    self.present = True
                    self.state = "読みました (離すと次へ)"
                    self.log(json.dumps({k: v for k, v in e.items() if k != "ev"}, ensure_ascii=False))
                elif e.get("ev") == "removed":
                    self.present = False
                    self.state = "カードをかざしてね"
                elif e.get("ev") == "error":
                    self.state = e.get("msg", "エラー")
                    self.app.say(self.state, 4)
        return dirty

    def status(self):
        return f"{len(self.hist)}枚  {'●' if self.present else ''}"

    def help(self):
        if self.detail is not None:
            return "↑↓:スクロール ESC:一覧へ L:記録"
        return "↑↓:選ぶ ENTER:中身 BS:消去 L:記録 ESC:戻る"

    def detail_lines(self, e):
        ls = [(f"種類   {e.get('type', '')}  {e.get('product', '')}", FG), (f"ID     {e.get('id', '')}", ACC)]
        if e.get("pmm"):
            ls.append((f"PMm    {e['pmm']}   System {e.get('sys', '')}", FG))
        if e.get("ndef_info"):
            ls.append((f"NDEF   {e['ndef_info']}", YEL))
        for r in e.get("ndef", []):
            ls.append((f"  {r.get('type', '')}", YEL))
            ls.append((f"  {r.get('text', '')}", FG))
        if e.get("dump"):
            ls.append(("--- ダンプ ---", SUB))
            ls += [(x, CYAN) for x in e["dump"]]
        return ls

    def on_key(self, kind, val):
        if self.detail is not None:
            if val in ("ESC", "ENTER"):
                self.detail = None
            elif val == "UP":
                self.detail.scroll(3)
            elif val == "DOWN":
                self.detail.scroll(-3)
            elif val == "l":
                self.toggle_rec()
            return None
        if val == "ESC":
            return "back"
        if val == "UP" and self.hist:
            self.sel = (self.sel - 1) % len(self.hist)
        elif val == "DOWN" and self.hist:
            self.sel = (self.sel + 1) % len(self.hist)
        elif val == "ENTER" and self.hist:
            box = LogBox()
            for t, c in self.detail_lines(self.hist[self.sel]):
                box.add(t, c)
            box.back = max(0, len(box.lines) - 10)            # 先頭から見せる
            self.detail = box
        elif val == "BS":
            self.hist, self.sel = [], 0
        elif val == "l":
            self.toggle_rec()
        return None

    def draw(self, img, d):
        app = self.app
        if self.detail is not None:
            self.detail.draw(app, d, 4, self.y0, LCD_W - 4, BY1)
            return
        # 上: いちばん新しいカード
        d.rounded_rectangle((4, self.y0, LCD_W - 4, self.y0 + 50), 6, fill=(22, 18, 34) if self.present else (18, 21, 29),
                            outline=ACC if self.present else (40, 46, 60), width=2 if self.present else 1)
        if self.hist:
            e = self.hist[0]
            app.fit(d, (12, self.y0 + 3), f"{e.get('product') or e.get('type')}", LCD_W - 30, app.font_bs, FG)
            app.mtext(d, (12, self.y0 + 19), e.get("id", ""), ACC, big=True)
            nd = e.get("ndef") or []
            sub = nd[0]["text"] if nd else e.get("type", "")
            app.fit(d, (12, self.y0 + 35), sub, LCD_W - 30, app.font_t, YEL if nd else SUB)
        else:
            d.text((12, self.y0 + 8), self.state, fill=FG if self.worker else WARN, font=app.font_s)
            d.text((12, self.y0 + 28), "Suica・NTAG・Mifare・電子ペーパーの札など", fill=SUB, font=app.font_t)
        d.text((8, self.y0 + 53), self.state if self.hist else "", fill=SUB, font=app.font_t)
        y0 = self.y0 + 67
        rh = 13
        rows = (BY1 - y0) // rh
        first = max(0, self.sel - rows + 1)
        for i, e in enumerate(self.hist[first:first + rows]):
            k = first + i
            y = y0 + i * rh
            if k == self.sel:
                d.rectangle((2, y - 1, LCD_W - 3, y + rh - 2), fill=ACC_DIM)
            app.mtext(d, (6, y), time.strftime("%H:%M:%S", time.localtime(e["t"])), SUB)
            app.fit(d, (64, y - 1), e.get("product") or e.get("type", ""), 130, app.font_t, FG)
            app.mtext(d, (200, y), e.get("id", "")[:18], CYAN)


# ================================================================ 4 MIDI
class MidiView(View):
    key, name = "midi", "MIDI"

    def link(self):
        if not self.src:
            return None
        now = time.time()
        grove = getattr(self, "kind", "") == "uart"
        side = "黄 (RX) ← Unit MIDI など" if grove else "楽器 → CPZ"
        if not self.reader:
            return "IN", REC, "切断 (ESC で選び直し)", False
        if getattr(self, "zero_warn", False) and now - self.reader.last_ev < 1.0:
            return "IN", WARN, "00 ばかり — 相手の電源 / Grove の 5V を確認", True
        if now - self.reader.last_ev < 0.3 and self.n_msg:
            return "IN", OK, f"受信中   {side}", True
        head = "開いています" if grove else "つながっています"
        if not self.n_msg:
            tail = "相手の有無は届くまで不明" if grove else "まだ何も来ていません"
            return "IN", (SUB if grove else OK), f"{head} — {tail}   {side}", False
        return "IN", OK, f"{head} — 無言 {int(now - self.reader.last_ev)}秒   {side}", False
    KIND_COL = {"on": ACC, "off": SUB, "cc": YEL, "pb": CYAN, "pc": (120, 230, 150), "sys": WARN, "rt": SUB}

    def __init__(self, app):
        super().__init__(app)
        self.pick = Picker()
        self.reader = None
        self.src = None
        self.box = LogBox()
        self.held = set()
        self.clock = collections.deque(maxlen=48)
        self.n_clock = self.n_as = self.n_msg = 0
        self.show_rt = False

    def enter(self):
        self.pick.set(B.list_midi_sources())

    def leave(self):
        self.close()
        super().leave()

    def open(self, item):
        try:
            self.reader = self.app.backend("MidiReader")(item[2]).start()
        except OSError as e:
            self.app.say(f"開けません: {e.strerror or e}", 4)
            return
        self.src = item[0]
        self.kind = item[2][0] if isinstance(item[2], tuple) else ""
        self.zero_warn = False
        self.box.clear()
        self.held.clear()
        self.box.add(f"--- {item[0]}  {item[1]} ---", ACC)
        self.log(f"open {item[0]} {item[2]}")

    def close(self):
        if self.reader:
            self.reader.stop()
            self.reader = None

    def tick(self):
        if not self.reader:
            return False
        dirty = False
        for ev in self.reader.events():
            if ev[0] == "error":
                self.box.add("--- " + ev[1] + " ---", REC)
                self.close()
                return True
            if ev[0] == "hint":
                self.box.add("--- " + ev[1] + " ---", REC)
                self.log("# " + ev[1])
                self.app.say(ev[1], 5)
                self.zero_warn = True
                dirty = True
                continue
            if ev[0] != "msg":
                continue
            m = ev[1]
            s = m[0]
            if s == 0xF8:
                self.n_clock += 1
                self.clock.append(time.time())
                if not self.show_rt:
                    continue
            if s == 0xFE:
                self.n_as += 1
                if not self.show_rt:
                    continue
            self.n_msg += 1
            hi = s & 0xF0
            if hi == 0x90 and len(m) > 2 and m[2] > 0:
                self.held.add(m[1])
            elif hi in (0x80, 0x90) and len(m) > 1:
                self.held.discard(m[1])
            elif hi == 0xB0 and len(m) > 1 and m[1] in (120, 123):
                self.held.clear()
            text, kind = B.describe_midi(m)
            self.box.add(text, self.KIND_COL.get(kind, FG))
            self.log(" ".join(f"{b:02X}" for b in m) + "  " + text)
            dirty = True
        return dirty

    def bpm(self):
        c = [t for t in self.clock if time.time() - t < 2]
        if len(c) < 6:
            return None
        return 60 / ((c[-1] - c[0]) / (len(c) - 1) * 24)

    def status(self):
        if not self.src:
            return "入力を選ぶ"
        b = self.bpm()
        return f"{self.src}  {self.n_msg}個" + (f"  ♩{b:.1f}" if b else "")

    def help(self):
        if not self.src:
            return "↑↓:選ぶ ENTER:開く R:探し直す ESC:戻る"
        return "T:Clock表示 SPC:止める ↑↓:遡る BS:消去 L:記録 ESC:戻る"

    def on_key(self, kind, val):
        if not self.src:
            if val == "ESC":
                return "back"
            if val in ("UP", "LEFT"):
                self.pick.move(-1)
            elif val in ("DOWN", "RIGHT", "TAB"):
                self.pick.move(1)
            elif val == "r":
                self.enter()
            elif val == "ENTER" and self.pick.cur():
                self.open(self.pick.cur())
            return None
        if val == "ESC":
            self.close()
            self.src = None
            self.enter()
        elif val == "t":
            self.show_rt = not self.show_rt
            self.app.say("Clock / ActiveSense も出します" if self.show_rt else "Clock は数えるだけにします")
        elif val == "SPACE":
            self.app.say("止めました (SPACE で再開)" if self.box.toggle_hold() else "再開")
        elif val == "UP":
            self.box.scroll(3)
        elif val == "DOWN":
            self.box.scroll(-3)
        elif val == "BS":
            self.box.clear()
            self.held.clear()
        elif val == "l":
            self.toggle_rec()
        return None

    def draw(self, img, d):
        app = self.app
        if not self.src:
            d.text((6, self.y0), "どの入力を見る?", fill=SUB, font=app.font_t)
            self.pick.draw(app, d, self.y0 + 14, ["MIDI の入力が見つかりません", "USB MIDI 機器を挿して R"])
            return
        # 88鍵 (A0〜C8) の帯。鳴っている音が光る
        x0, y0, w = 4, self.y0, LCD_W - 8
        white = [n for n in range(21, 109) if n % 12 not in (1, 3, 6, 8, 10)]
        kw = w / len(white)
        for i, n in enumerate(white):
            x = x0 + i * kw
            d.rectangle((x, y0, x + kw - 1, y0 + 16), fill=ACC if n in self.held else (200, 204, 214))
        for i, n in enumerate(white):
            if (n + 1) % 12 in (1, 3, 6, 8, 10) and n + 1 < 109:
                x = x0 + (i + 1) * kw - kw * 0.3
                d.rectangle((x, y0, x + kw * 0.6, y0 + 9), fill=ACC if n + 1 in self.held else (30, 32, 40))
        held = " ".join(B.note_name(n) for n in sorted(self.held)[:8])
        d.text((6, y0 + 18), f"鳴っている音: {held or '-'}", fill=FG if held else SUB, font=app.font_t)
        rt = f"Clock {self.n_clock}  AS {self.n_as}"
        d.text((LCD_W - 6 - app.font_t.getlength(rt), y0 + 18), rt, fill=SUB, font=app.font_t)
        self.box.draw(app, d, 4, y0 + 32, LCD_W - 4, BY1)


# ================================================================ 5 I2C
class I2cView(View):
    key, name = "i2c", "I2C"

    def link(self):
        if self.err and not self.worker:
            return "IN/OUT", REC, self.err, False
        if not self.worker:
            return None
        lit = time.time() - self.worker.last_ev < 0.3
        g = f"  Grove={self.grove}" if self.grove else ""
        return "IN/OUT", OK, f"i2c-{self.bus} を2秒ごとに問い合わせ — {len(self.found)}個が返事{g}", lit

    def __init__(self, app):
        super().__init__(app)
        self.buses = []
        self.bus = None
        self.worker = None
        self.found = {}
        self.base = None
        self.cur = 0x44
        self.err = ""
        self.scans = 0
        self.grove = None
        self.grove_orig = None
        self.grove_changed = False

    def enter(self):
        self.buses = B.list_i2c_buses() if not self.app.sim else [1]
        if not self.buses:
            self.err = "I2C バスがありません (raspi-config で I2C を有効に)"
            return
        self.bus = 1 if 1 in self.buses else self.buses[0]
        if not self.app.sim:
            self.grove, self.grove_orig = B.grove_mode()
        else:
            self.grove = "I2C"
        self.start()

    def start(self):
        if self.worker:
            self.worker.stop()
        self.found, self.scans, self.err = {}, 0, ""
        self.base = self.load_base()
        self.worker = self.app.backend("I2cScanner")(self.bus).start()

    def leave(self):
        if self.worker:
            self.worker.stop()
            self.worker = None
        if self.grove_changed and self.grove_orig:
            B.restore_grove(self.grove_orig)               # Grove を元 (UART など) に戻す
            self.grove_changed = False
        super().leave()

    def base_path(self):
        return os.path.join(CFGDIR, f"i2c-base-{self.bus}.json")

    def load_base(self):
        if self.app.sim:
            return {0x34, 0x55, 0x10, 0x51, 0x68, 0x43}
        try:
            return set(json.load(open(self.base_path())))
        except (OSError, ValueError):
            return None

    def tick(self):
        if not self.worker:
            return False
        dirty = False
        for ev in self.worker.events():
            dirty = True
            if ev[0] == "error":
                self.err = ev[1]
            elif ev[0] == "scan" and ev[1] == self.bus:
                new = ev[2]
                if self.scans:
                    for a in sorted(set(new) - set(self.found)):
                        self.log(f"+0x{a:02X}  {B.I2C_HINTS.get(a, '')}")
                        if self.base is not None and a not in self.base:
                            self.app.say(f"0x{a:02X} が見つかりました  {B.I2C_HINTS.get(a, '')}", 3)
                            self.cur = a
                    for a in sorted(set(self.found) - set(new)):
                        self.log(f"-0x{a:02X}")
                else:
                    self.log("scan i2c-%d: %s" % (self.bus, " ".join(f"{a:02X}" for a in sorted(new))))
                self.found = new
                self.scans += 1
                self.err = ""
        return dirty

    def status(self):
        auto = "自動" if (self.worker and self.worker.auto) else "手動"
        return f"i2c-{self.bus}  {len(self.found)}個  {auto}" if self.bus is not None else ""

    def snapshot(self):
        out = [f"開始時点の i2c-{self.bus} (UU = ﾄﾞﾗｲﾊﾞが使用中):"]
        for a in sorted(self.found):
            out.append(f"  0x{a:02X} {self.found[a]}  {B.I2C_HINTS.get(a, '')}")
        return out

    def help(self):
        return "方向:選ぶ B:本体を記録 G:Grove切替 TAB:バス SPC:自動 R:再 L:記録"

    def on_key(self, kind, val):
        if val == "ESC":
            return "back"
        if not self.worker:
            return None
        if val == "LEFT":
            self.cur = max(0x08, self.cur - 1)
        elif val == "RIGHT":
            self.cur = min(0x77, self.cur + 1)
        elif val == "UP":
            self.cur = self.cur - 16 if self.cur - 16 >= 0x08 else self.cur
        elif val == "DOWN":
            self.cur = self.cur + 16 if self.cur + 16 <= 0x77 else self.cur
        elif val == "b":
            self.base = set(self.found)
            if not self.app.sim:
                os.makedirs(CFGDIR, exist_ok=True)
                json.dump(sorted(self.base), open(self.base_path(), "w"))
            self.app.say(f"今の {len(self.base)}個を「本体」として記録。挿した物が NEW で光ります", 4)
        elif val == "g":
            self.toggle_grove()
        elif val == "TAB" and len(self.buses) > 1:
            self.bus = self.buses[(self.buses.index(self.bus) + 1) % len(self.buses)]
            self.start()
        elif val == "SPACE":
            self.worker.auto = not self.worker.auto
            self.worker.rescan()
            self.app.say("2秒ごとに探します" if self.worker.auto else "R を押した時だけ探します")
        elif val == "r":
            self.worker.rescan()
        elif val == "l":
            self.toggle_rec()
        return None

    def toggle_grove(self):
        if self.grove is None:
            self.app.say("Grove の切替が読めません (pinctrl)", 3)
            return
        to = "UART" if self.grove == "I2C" else "I2C"
        if self.app.sim or B.set_grove_mode(to):
            self.grove = to
            self.grove_changed = True
            self.worker.rescan()
            self.app.say(f"Grove を {to} にしました (抜けると元に戻します)", 3)
        else:
            self.app.say("切り替えられません (gpio グループ / pinctrl)", 3)

    def draw(self, img, d):
        app = self.app
        if self.bus is None:
            d.text((10, self.y0 + 20), self.err, fill=WARN, font=app.font_s)
            return
        cw, ch, x0, y0 = 18, (10 if self.y0 > BY0 else 11), 22, self.y0 + 11   # 帯がある時は1行を詰める
        for c in range(16):
            app.mtext(d, (x0 + c * cw + 5, self.y0), f"{c:X}", SUB)
        for r in range(8):
            app.mtext(d, (2, y0 + r * ch), f"{r:X}0", SUB)
            for c in range(16):
                a = r * 16 + c
                x, y = x0 + c * cw, y0 + r * ch
                if a < 0x08 or a > 0x77:
                    continue
                st = self.found.get(a)
                new = st and self.base is not None and a not in self.base
                gone = not st and self.base is not None and a in self.base and self.scans
                if new:
                    d.rectangle((x, y, x + cw - 2, y + ch - 1), fill=ACC)
                    tc = (10, 10, 20)
                elif st == "UU":
                    d.rectangle((x, y, x + cw - 2, y + ch - 1), fill=(40, 50, 70))
                    tc = (160, 180, 210)
                elif st:
                    d.rectangle((x, y, x + cw - 2, y + ch - 1), fill=(60, 64, 80))
                    tc = FG
                else:
                    tc = WARN if gone else (52, 56, 70)
                txt = ("UU" if st == "UU" else f"{a:02X}") if st else ("--" if gone else "·")
                app.mtext(d, (x + 2 if st or gone else x + 6, y - 1), txt, tc)
                if a == self.cur:
                    d.rectangle((x - 1, y - 1, x + cw - 1, y + ch), outline=YEL)
        a = self.cur
        st = self.found.get(a)
        word = ("NEW " if st and self.base is not None and a not in self.base else "") + \
               ({"ok": "応答あり", "UU": "ドライバ使用中"}.get(st, "応答なし"))
        hint = B.I2C_HINTS.get(a, "")
        yy = y0 + 8 * ch + 2
        app.fit(d, (4, yy), f"0x{a:02X} {word}" + (f"  候補: {hint}" if hint else ""), LCD_W - 8, app.font_t,
                ACC if st else SUB)
        if self.err:
            app.fit(d, (4, yy + 12), self.err, LCD_W - 8, app.font_t, WARN)
        else:
            nb = "未記録 (B で記録)" if self.base is None else f"本体 {len(self.base)}"
            g = f"Grove: {self.grove or '?'}" + (" (G で I2C)" if self.grove == "UART" else "")
            app.fit(d, (4, yy + 12), f"{nb}  今 {len(self.found)}  {g}  電源: 設定>ExtPort", LCD_W - 8,
                    app.font_t, SUB)


# ================================================================ 6 IR
class IrView(View):
    """受信 (リモコン → CPZ) と、覚えた信号の送信 (CPZ → 機器)。
    TAB で 受信 ⇔ ライブラリ。受信で S = 覚える (グループ → 名前)"""
    key, name = "ir", "IR"
    PRESS = 0.5                   # この秒数以内に空白付きで続いたフレームは同じ1回の押下 (ダイキンは3フレーム)
    MAXF = 8                      # 1回の押下で覚えるフレーム数の上限 (押しっぱなしのリピート対策)

    def __init__(self, app):
        super().__init__(app)
        self.worker = None
        self.hist = []
        self.sel = 0
        self.detail = None
        self.dev = None
        self.tx = None
        self.mode = "rx"          # rx / lib
        self.lib = {"groups": []}
        self.path = os.path.join("/tmp/hexaprobe-sim" if app.sim else CFGDIR, "ir.json")
        self.gsel = self.bsel = 0
        self.group = None         # 開いているグループの番号 (None = グループ一覧)
        self.inp = None           # 名前入力 {"title", "text", "ok"}
        self.pick = None          # 選択 {"title", "items", "sel", "ok"}
        self.armed = None         # 削除の確認 (もう一度 BS)
        self.sending = None       # (名前, 終わる時刻)
        self.mute = 0.0           # 自分の送信を受信しないように
        self.echo = 0             # 送信中に受光部が拾った自分の光 (LED が光った証拠)
        self.tx_res = None        # 送信ｽﾚｯﾄﾞの結果 ("ok", ms) / ("err", 文)

    @property
    def typing(self):
        return self.inp is not None

    # ---------------------------------------------------------------- ライブラリ (~/.config/hexaprobe/ir.json)
    def load(self):
        try:
            with open(self.path) as f:
                lib = json.load(f)
            if isinstance(lib.get("groups"), list):
                self.lib = lib
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.lib, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError as e:
            self.app.say(f"保存できません: {e.strerror or e}", 4)

    def groups(self):
        return self.lib["groups"]

    def buttons(self):
        g = self.groups()
        return g[self.group]["buttons"] if self.group is not None and self.group < len(g) else []

    # ---------------------------------------------------------------- 状態
    def link(self):
        now = time.time()
        if self.sending and now < self.sending[1] + 0.3:
            return "OUT", YEL, f"送信中  {self.sending[0]}   CPZ → 機器 ({os.path.basename(self.tx or '')})", True
        if self.mode == "lib":
            if not self.tx:
                return "OUT", REC, "送信機がありません — sh install.sh --ir → 再起動", False
            return "OUT", OK, f"送れます — {os.path.basename(self.tx)} (GPIO12)   CPZ の先を機器に向けてね", False
        if not self.worker:
            return "IN", REC, "受光部がありません", False
        lit = now - self.worker.last_ev < 0.4
        dev = os.path.basename(self.dev or "")
        if lit:
            return "IN", OK, f"受信中   リモコン → 受光部 ({dev})", True
        return "IN", OK, f"待っています — 受光部 {dev} (GPIO13)   リモコン → CPZ", False

    def enter(self):
        self.load()
        self.tx = B.ir_tx_device() if not self.app.sim else "/dev/lirc0"
        self.dev = B.ir_device() if not self.app.sim else "/dev/lirc1"
        if not self.dev:
            return
        try:
            self.worker = self.app.backend("IrReader")(self.dev).start()
        except OSError as e:
            self.app.say(f"開けません: {e.strerror or e}", 4)

    def leave(self):
        if self.worker:
            self.worker.stop()
            self.worker = None
        super().leave()

    def tick(self):
        dirty = bool(self.sending and time.time() < self.sending[1] + 0.5)
        res = self.tx_res
        if res and time.time() > self.mute:       # 送り終わった → 結果を出す
            self.tx_res = None
            dirty = True
            if res[0] == "err":
                self.app.say(res[1], 5)
            else:
                seen = f"自分の光も受光部で {self.echo} 回見えた (LED OK)" if self.echo else \
                    "受光部では自分の光が見えず"
                self.app.say(f"送りました {res[1]:.0f}ms — {seen}", 4)
            self.log(f"送信結果 {res}  こだま {self.echo}")
        if not self.worker:
            return dirty
        for ev in self.worker.events():
            dirty = True
            if ev[0] == "error":
                self.app.say(ev[1], 4)
                continue
            if ev[0] != "frame":
                continue
            durs, now = ev[1], time.time()
            if now < self.mute:                   # 自分の送信のこだま → 数えるだけ (LED が光った証拠)
                self.echo += 1
                self.log(f"  (自分の光) {B.decode_ir(durs)[0]}  {len(durs)}区間")
                continue
            gap = ev[3] if len(ev) > 3 else None
            proto, text, key = B.decode_ir(durs)
            top = self.hist[0] if self.hist else None
            inpress = top is not None and gap is not None and now - top["t"] < self.PRESS
            if inpress and len(top["frames"]) < self.MAXF:
                top["frames"].append({"gap": round(gap / 1000, 1), "durs": durs})
            if top and now - top["t"] < 0.6 and (key == top["key"] or
                                                 (text == "リピート" and proto == top["proto"])):
                top["n"] += 1
                top["t"] = now
                continue
            if inpress:                           # 1回の押下の続き (エアコンの2枚目など) → 長い方を見出しに
                top["t"] = now
                if len(durs) > len(top["durs"]):
                    top.update(proto=proto, text=text, key=key, durs=durs)
                self.log(f"  +{gap / 1000:.1f}ms  {proto}  {text}  raw {' '.join(map(str, durs))}")
                continue
            self.hist.insert(0, {"t": now, "t0": now, "proto": proto, "text": text, "key": key, "n": 1,
                                 "durs": durs, "frames": [{"gap": 0, "durs": durs}]})
            self.hist = self.hist[:60]
            self.sel = 0
            self.log(f"{proto}  {text}  raw {' '.join(map(str, durs))}")
        return dirty

    def status(self):
        if self.mode == "lib":
            return f"{len(self.groups())}グループ"
        return f"{len(self.hist)}件" if self.dev else "受信機なし"

    def help(self):
        if self.inp:
            return "英数字で入力  BS:1字消す ENTER:決定 ESC:やめる"
        if self.pick:
            return "↑↓:選ぶ ENTER:決定 ESC:やめる"
        if self.armed:
            return "もう一度 BS で削除 / ほかのキーでやめる"
        if self.detail is not None:
            return "↑↓:スクロール ESC:一覧へ L:記録"
        if self.mode == "lib":
            if self.group is None:
                return "ENTER:開く N:名前 G:新規 BS:削除 TAB:受信へ"
            return "ENTER:送信 N:名前 M:移動 U/J:並べ替え BS:削除 ESC:戻る"
        return "S:覚える ENTER:生データ BS:消去 TAB:ﾗｲﾌﾞﾗﾘ L:記録"

    # ---------------------------------------------------------------- 入力・選択の小窓
    def ask_name(self, title, text, ok):
        self.inp = {"title": title, "text": text, "ok": ok}

    def ask_pick(self, title, items, ok, sel=0):
        self.pick = {"title": title, "items": items, "sel": sel, "ok": ok}

    def key_inp(self, kind, val):
        p = self.inp
        if val == "ESC":
            self.inp = None
        elif val == "ENTER":
            t = p["text"].strip()
            if t:
                self.inp = None
                p["ok"](t)
        elif val == "BS":
            p["text"] = p["text"][:-1]
        elif val == "SPACE":
            p["text"] = (p["text"] + " ")[:24]
        elif kind == "CHAR" and len(val) == 1:
            p["text"] = (p["text"] + val)[:24]

    def key_pick(self, val):
        p = self.pick
        if val == "ESC":
            self.pick = None
        elif val == "UP":
            p["sel"] = (p["sel"] - 1) % len(p["items"])
        elif val == "DOWN":
            p["sel"] = (p["sel"] + 1) % len(p["items"])
        elif val == "ENTER":
            self.pick = None
            p["ok"](p["sel"])

    # ---------------------------------------------------------------- 覚える
    def learn(self, e):
        frames = [dict(f) for f in e["frames"]]
        frames[0]["gap"] = 0
        btn = {"name": "", "proto": e["proto"], "text": e["text"],
               "carrier": 40000 if e["proto"].startswith("SONY") else 38000, "frames": frames}
        default = e["text"] if e["text"] not in ("リピート",) else e["proto"]
        default = " ".join(default.split("  (")[0].split())[:16]

        def to_group(gi):
            def named(name):
                btn["name"] = name
                self.groups()[gi]["buttons"].append(btn)
                self.save()
                self.app.say(f"覚えました: {self.groups()[gi]['name']} / {name}")
                self.log(f"覚えた {self.groups()[gi]['name']} / {name}  {len(frames)}フレーム")
            self.ask_name(f"ボタンの名前  ({len(frames)}フレーム)", default, named)

        def picked(i):
            if i < len(self.groups()):
                return to_group(i)

            def made(name):
                self.groups().append({"name": name, "buttons": []})
                to_group(len(self.groups()) - 1)
            self.ask_name("新しいグループの名前", "", made)
        items = [f"{g['name']}  ({len(g['buttons'])})" for g in self.groups()] + ["+ 新しいグループ"]
        self.ask_pick("どのグループに入れる?", items, picked, min(self.gsel, len(items) - 1))

    # ---------------------------------------------------------------- 送る
    def send(self, b):
        if not self.tx:
            self.app.say("送信機がありません (sh install.sh --ir → 再起動)", 4)
            return
        dur = B.ir_frames_ms(b["frames"]) / 1000
        now = time.time()
        self.sending = (b["name"], now + dur)
        self.mute = now + dur + 0.3
        self.log(f"送信 {b['name']}  {b['proto']}  {len(b['frames'])}フレーム")
        self.echo = 0
        if self.app.sim:
            self.tx_res = ("ok", dur * 1000)
            return

        def run():
            t0 = time.time()
            try:
                B.ir_send(self.tx, b["frames"], b.get("carrier", 38000))
                self.tx_res = ("ok", (time.time() - t0) * 1000)
            except OSError as e:
                self.tx_res = ("err", f"送れません ({self.tx}): {e.strerror or e}")
            self.mute = max(self.mute, time.time() + 0.3)
        threading.Thread(target=run, daemon=True).start()

    # ---------------------------------------------------------------- キー
    def on_key(self, kind, val):
        if self.inp:
            return self.key_inp(kind, val)
        if self.pick:
            return self.key_pick(val)
        if self.armed:
            act, self.armed = self.armed, None
            if val == "BS":
                act()
            return None
        if self.detail is not None:
            if val in ("ESC", "ENTER"):
                self.detail = None
            elif val == "UP":
                self.detail.scroll(3)
            elif val == "DOWN":
                self.detail.scroll(-3)
            elif val == "l":
                self.toggle_rec()
            return None
        if val == "l":
            self.toggle_rec()
        elif val == "TAB":
            self.mode = "lib" if self.mode == "rx" else "rx"
        elif self.mode == "lib":
            return self.key_lib(val)
        else:
            return self.key_rx(val)
        return None

    def key_rx(self, val):
        if val == "ESC":
            return "back"
        if val == "UP" and self.hist:
            self.sel = (self.sel - 1) % len(self.hist)
        elif val == "DOWN" and self.hist:
            self.sel = (self.sel + 1) % len(self.hist)
        elif val == "s" and self.hist:
            self.learn(self.hist[self.sel])
        elif val == "ENTER" and self.hist:
            e = self.hist[self.sel]
            box = LogBox()
            box.add(f"{e['proto']}  {e['text']}", ACC)
            box.add(f"区間 {len(e['durs'])}  合計 {sum(e['durs']) / 1000:.1f}ms  ×{e['n']}"
                    f"  {len(e['frames'])}フレーム", SUB)
            for k, f in enumerate(e["frames"]):
                if len(e["frames"]) > 1:
                    box.add(f"-- フレーム{k + 1}" + (f"  (空白 {f['gap']}ms)" if k else ""), YEL)
                row = []
                for i, v in enumerate(f["durs"]):
                    row.append(("P" if i % 2 == 0 else "S") + str(v))
                    if len(row) == 6:
                        box.add(" ".join(row), FG)
                        row = []
                if row:
                    box.add(" ".join(row), FG)
            box.back = max(0, len(box.lines) - 10)
            self.detail = box
        elif val == "BS":
            self.hist, self.sel = [], 0
        return None

    def key_lib(self, val):
        gs = self.groups()
        if self.group is None:
            if val == "ESC":
                return "back"
            if val == "UP" and gs:
                self.gsel = (self.gsel - 1) % len(gs)
            elif val == "DOWN" and gs:
                self.gsel = (self.gsel + 1) % len(gs)
            elif val in ("ENTER", "RIGHT") and gs:
                self.group, self.bsel = self.gsel, 0
            elif val == "g":
                def made(name):
                    gs.append({"name": name, "buttons": []})
                    self.gsel = len(gs) - 1
                    self.save()
                self.ask_name("新しいグループの名前", "", made)
            elif val == "n" and gs:
                g = gs[self.gsel]

                def ren(name):
                    g["name"] = name
                    self.save()
                self.ask_name("グループの名前", g["name"], ren)
            elif val == "BS" and gs:
                g = gs[self.gsel]

                def kill():
                    gs.remove(g)
                    self.gsel = max(0, min(self.gsel, len(gs) - 1))
                    self.save()
                    self.app.say(f"消しました: {g['name']}")
                self.armed = kill
                self.app.say(f"「{g['name']}」とボタン{len(g['buttons'])}個を消す? もう一度 BS", 3)
            elif val in ("u", "j") and gs:
                self.gsel = self.move(gs, self.gsel, -1 if val == "u" else 1)
            return None
        bs = self.buttons()
        if val in ("ESC", "LEFT"):
            self.group = None
        elif val == "UP" and bs:
            self.bsel = (self.bsel - 1) % len(bs)
        elif val == "DOWN" and bs:
            self.bsel = (self.bsel + 1) % len(bs)
        elif val in ("ENTER", "SPACE") and bs:
            self.send(bs[self.bsel])
        elif val == "n" and bs:
            b = bs[self.bsel]

            def ren(name):
                b["name"] = name
                self.save()
            self.ask_name("ボタンの名前", b["name"], ren)
        elif val == "m" and bs and len(gs) > 1:
            b = bs[self.bsel]
            others = [i for i in range(len(gs)) if i != self.group]

            def moved(k):
                bs.remove(b)
                gs[others[k]]["buttons"].append(b)
                self.bsel = max(0, min(self.bsel, len(bs) - 1))
                self.save()
                self.app.say(f"移しました → {gs[others[k]]['name']}")
            self.ask_pick(f"「{b['name']}」をどこへ?", [gs[i]["name"] for i in others], moved)
        elif val == "BS" and bs:
            b = bs[self.bsel]

            def kill():
                bs.remove(b)
                self.bsel = max(0, min(self.bsel, len(bs) - 1))
                self.save()
                self.app.say(f"消しました: {b['name']}")
            self.armed = kill
            self.app.say(f"「{b['name']}」を消す? もう一度 BS", 3)
        elif val in ("u", "j") and bs:
            self.bsel = self.move(bs, self.bsel, -1 if val == "u" else 1)
        return None

    def move(self, arr, i, d):
        j = i + d
        if 0 <= j < len(arr):
            arr[i], arr[j] = arr[j], arr[i]
            self.save()
            return j
        return i

    # ---------------------------------------------------------------- 描画
    def rows(self, d, y0, items, sel, fn):
        """items を1行13pxで並べる。fn(d, y, item, 選択中?)"""
        rh = 13
        n = max(1, (BY1 - y0) // rh)
        first = max(0, sel - n + 1)
        for i, it in enumerate(items[first:first + n]):
            y = y0 + i * rh
            if first + i == sel:
                d.rectangle((2, y - 1, LCD_W - 3, y + rh - 2), fill=ACC_DIM)
            fn(d, y, it, first + i == sel)

    def draw(self, img, d):
        app = self.app
        if self.detail is not None:
            self.detail.draw(app, d, 4, self.y0, LCD_W - 4, BY1)
        elif self.mode == "lib":
            self.draw_lib(d)
        else:
            self.draw_rx(d)
        if self.pick:
            self.draw_pick(d)
        if self.inp:
            self.draw_inp(d)

    def tabs(self, d, title, right=""):
        app = self.app
        x = 6
        for m, t in (("rx", "受信"), ("lib", "ライブラリ")):
            w = int(d.textlength(t, font=app.font_t)) + 12
            on = m == self.mode
            d.rounded_rectangle((x, self.y0, x + w, self.y0 + 13), 4, fill=ACC if on else None,
                                outline=ACC if on else NA)
            d.text((x + 6, self.y0), t, fill=(10, 10, 14) if on else SUB, font=app.font_t)
            x += w + 4
        app.fit(d, (x + 4, self.y0), title, LCD_W - x - 60, app.font_t, FG)
        if right:
            d.text((LCD_W - 8 - d.textlength(right, font=app.font_t), self.y0), right, fill=SUB, font=app.font_t)

    def draw_rx(self, d):
        app = self.app
        if not self.dev:
            self.tabs(d, "")
            for i, t in enumerate(["赤外線の受信機がまだ有効になっていません", "",
                                   "1. sh install.sh --ir   (GPIO13 の受信を有効化)",
                                   "2. sudo reboot", "3. もう一度ここを開く   (TAB = ライブラリ)"]):
                d.text((8, self.y0 + 20 + i * 15), t, fill=WARN if i == 0 else FG,
                       font=app.font_s if i == 0 else app.font_t)
            return
        self.tabs(d, "")
        y = self.y0 + 17
        d.rounded_rectangle((4, y, LCD_W - 4, y + 36), 6, fill=(18, 21, 29), outline=(40, 46, 60))
        if self.hist:
            e = self.hist[0]
            lit = time.time() - e["t"] < 0.4
            d.text((12, y + 1), e["proto"], fill=ACC if lit else FG, font=app.font_bs)
            tag = (f"{len(e['frames'])}ﾌﾚｰﾑ  " if len(e["frames"]) > 1 else "") + (f"×{e['n']}" if e["n"] > 1 else "")
            if tag:
                d.text((LCD_W - 12 - d.textlength(tag, font=app.font_bs), y + 1), tag, fill=YEL, font=app.font_bs)
            app.fit(d, (12, y + 18), e["text"], LCD_W - 30, app.font_s, ACC)
        else:
            d.text((12, y + 3), "リモコンを向けてボタンを押してね", fill=FG, font=app.font_s)
            d.text((12, y + 20), f"受信: {self.dev}   覚えるときは S", fill=SUB, font=app.font_t)

        def row(d, y, e, on):
            app.mtext(d, (6, y), time.strftime("%H:%M:%S", time.localtime(e["t0"])), SUB)
            d.text((64, y - 1), e["proto"], fill=FG, font=app.font_t)
            extra = (f"  [{len(e['frames'])}]" if len(e["frames"]) > 1 else "") + (f"  ×{e['n']}" if e["n"] > 1 else "")
            app.fit(d, (112, y - 1), e["text"] + extra, LCD_W - 118, app.font_t, CYAN)
        self.rows(d, y + 41, self.hist, self.sel, row)

    def draw_lib(self, d):
        app = self.app
        gs = self.groups()
        if self.group is None:
            self.tabs(d, "グループ", f"{len(gs)}個")
            if not gs:
                for i, t in enumerate(["まだ何も覚えていません", "",
                                       "1. TAB で受信に戻ってリモコンのボタンを押す",
                                       "2. 一覧で選んで S → グループ → 名前",
                                       "G でグループだけ先に作ることもできます"]):
                    d.text((8, self.y0 + 20 + i * 15), t, fill=FG if i else WARN,
                           font=app.font_s if i == 0 else app.font_t)
                return

            def row(d, y, g, on):
                app.fit(d, (8, y - 1), g["name"], LCD_W - 70, app.font_t, FG if on else (200, 200, 210))
                t = f"{len(g['buttons'])}個  ›"
                d.text((LCD_W - 10 - d.textlength(t, font=app.font_t), y - 1), t, fill=SUB, font=app.font_t)
            self.rows(d, self.y0 + 18, gs, self.gsel, row)
            return
        g = gs[self.group]
        bs = g["buttons"]
        self.tabs(d, f"‹ {g['name']}", f"{len(bs)}個")
        if not bs:
            d.text((8, self.y0 + 22), "ボタンがありません — 受信で S", fill=SUB, font=app.font_s)
            return
        now = time.time()

        def row(d, y, b, on):
            busy = self.sending and self.sending[0] == b["name"] and now < self.sending[1] + 0.3 and on
            if busy:
                d.rectangle((2, y - 1, LCD_W - 3, y + 11), fill=(70, 60, 20))
            app.fit(d, (8, y - 1), b["name"], 150, app.font_t, YEL if busy else FG)
            nf = len(b["frames"])
            app.fit(d, (164, y - 1), b["proto"] + (f" ×{nf}" if nf > 1 else ""), LCD_W - 170, app.font_t, CYAN)
        self.rows(d, self.y0 + 18, bs, self.bsel, row)

    def box(self, d, y0, y1):
        d.rounded_rectangle((14, y0, LCD_W - 14, y1), 7, fill=(12, 14, 20), outline=ACC, width=2)

    def draw_pick(self, d):
        app = self.app
        p = self.pick
        n = min(len(p["items"]), 6)
        y0 = self.y0 + 6
        self.box(d, y0, y0 + 22 + n * 13)
        d.text((24, y0 + 4), p["title"], fill=ACC, font=app.font_bs)
        first = max(0, p["sel"] - n + 1)
        for i, t in enumerate(p["items"][first:first + n]):
            y = y0 + 21 + i * 13
            if first + i == p["sel"]:
                d.rectangle((20, y - 1, LCD_W - 20, y + 11), fill=ACC_DIM)
            app.fit(d, (26, y - 1), t, LCD_W - 52, app.font_t, YEL if t.startswith("+") else FG)

    def draw_inp(self, d):
        app = self.app
        p = self.inp
        y0 = self.y0 + 18
        self.box(d, y0, y0 + 58)
        d.text((24, y0 + 4), p["title"], fill=ACC, font=app.font_bs)
        d.rectangle((22, y0 + 22, LCD_W - 22, y0 + 40), fill=(28, 32, 44))
        app.fit(d, (26, y0 + 24), p["text"] + "_", LCD_W - 52, app.font_s, FG)
        d.text((24, y0 + 43), "英数字 (Shift で大文字)  1〜24文字", fill=SUB, font=app.font_t)


# ================================================================ 7 TEST (導通チェック)
class TestView(View):
    """G22 (1kΩ 経由) と GND の2本のテスト線。つながったら鳴る / 断線探しモードでは離れたら鳴る。
    gpiod ならエッジの時刻 (ns) で瞬断の長さまで出す"""
    key, name = "test", "TEST"

    def link(self):
        if self.err or not self.worker:
            return "IN", REC, self.err or "G22 を使えません", False
        if self.conn:
            return "IN", OK, "導通 — G22 が GND とつながっています", True
        return "IN", SUB, "開放 — G22 (赤) と GND (黒) の間を測っています", False
    GLITCH = 0.05                 # これより短い「つながり/離れ」は瞬間的なもの (瞬断・チャタリング)
    SPAN = 10.0                   # 波形の表示秒数

    def __init__(self, app):
        super().__init__(app)
        self.worker = None
        self.beep = None
        self.conn = None
        self.t_change = None          # 最後に変わった時刻 (ns, エッジの時計)
        self.hist = collections.deque(maxlen=400)   # (monotonic秒, つながった?)
        self.box = LogBox()
        self.n_touch = self.n_glitch = 0
        self.find_break = False       # True = 断線探し (離れたら鳴る)
        self.err = ""
        self.last_dur = None

    def enter(self):
        try:
            self.worker = self.app.backend("ContinuityReader")().start()
        except Exception as e:
            self.err = str(e)
            return
        if not self.app.sim:
            self.beep = B.Beeper()
            if self.beep.err:
                self.app.say(self.beep.err, 4)
        self.app.say("電源を切った回路だけ当ててね", 3)
        self.log(f"start {getattr(self.worker, 'info', '')}")

    def leave(self):
        if self.worker:
            self.worker.stop()
            self.worker = None
        if self.beep:
            self.beep.close()
            self.beep = None
        super().leave()

    def tick(self):
        if not self.worker:
            return False
        dirty = False
        for ev in self.worker.events():
            dirty = True
            if ev[0] == "error":
                self.err = ev[1]
                self.app.say(ev[1], 4)
                continue
            if ev[0] != "level":
                continue
            _, conn, tns = ev
            if conn == self.conn:
                continue
            if self.conn is not None and self.t_change is not None:
                dur = (tns - self.t_change) / 1e9
                self.last_dur = dur
                was = "導通" if self.conn else "開放"
                short = dur < self.GLITCH
                if short:
                    self.n_glitch += 1
                    word = "瞬断" if not self.conn else "瞬間接触"
                    self.box.add(f"{time.strftime('%H:%M:%S')}  {word} {dur * 1000:.1f}ms", WARN)
                    self.log(f"{word} {dur * 1000:.2f}ms")
                else:
                    self.box.add(f"{time.strftime('%H:%M:%S')}  {was} {dur:.2f}s → {'導通' if conn else '開放'}",
                                 ACC if conn else SUB)
                    self.log(f"{was} {dur:.3f}s -> {'CONN' if conn else 'OPEN'}")
            if conn:
                self.n_touch += 1
            self.conn, self.t_change = conn, tns
            self.hist.append((time.monotonic(), conn))
            if self.beep:
                ring = conn != self.find_break
                self.beep.set(ring, 0.06 if ring else 0)       # 一瞬でも聞こえるように 60ms は鳴らす
        return dirty or bool(self.hist)                       # 波形を流す

    def status(self):
        st = "?" if self.conn is None else ("導通" if self.conn else "開放")
        mode = "断線探し" if self.find_break else "導通で鳴る"
        mute = " 消音" if (self.beep and self.beep.muted) else ""
        return f"{st}  {mode}{mute}"

    def help(self):
        return "T:導通/断線探し S:音 BS:消去 ↑↓:遡る L:記録 ESC:戻る"

    def on_key(self, kind, val):
        if val == "ESC":
            return "back"
        if val == "t":
            self.find_break = not self.find_break
            self.app.say("断線探し: 離れた瞬間に鳴ります。線を曲げながら当てて" if self.find_break
                         else "導通チェック: つながったら鳴ります", 3)
            if self.beep and self.conn is not None:
                self.beep.set(self.conn != self.find_break)
        elif val == "s" and self.beep:
            self.beep.muted = not self.beep.muted
            self.app.say("消音" if self.beep.muted else "音を出します")
        elif val == "BS":
            self.box.clear()
            self.n_touch = self.n_glitch = 0
        elif val == "UP":
            self.box.scroll(3)
        elif val == "DOWN":
            self.box.scroll(-3)
        elif val == "l":
            self.toggle_rec()
        return None

    def draw(self, img, d):
        app = self.app
        if not self.worker:
            for i, t in enumerate(["G22 が読めません", self.err, "",
                                   "python3-libgpiod か pinctrl が要ります",
                                   "(sh install.sh で入ります。gpio グループも)"]):
                app.fit(d, (10, self.y0 + 6 + i * 16), t, LCD_W - 20, app.font_s if i == 0 else app.font_t,
                        WARN if i == 0 else FG)
            return
        # 左: 大きな状態
        on = bool(self.conn)
        alarm = self.conn is not None and (on != self.find_break)
        box = (4, self.y0, 120, self.y0 + 62)
        d.rounded_rectangle(box, 8, fill=(30, 22, 46) if on else (18, 21, 29),
                            outline=(ACC if on else (60, 66, 80)) if not alarm or not self.find_break else WARN,
                            width=3 if alarm else 1)
        cx, cy = 26, self.y0 + 31
        d.ellipse((cx - 13, cy - 13, cx + 13, cy + 13), fill=ACC if on else (40, 44, 56))
        word = "?" if self.conn is None else ("導通" if on else "開放")
        d.text((46, self.y0 + 10), word, fill=FG if on else SUB, font=app.font_big)
        dur = ""
        if self.t_change is not None and self.hist:
            dur = f"{time.monotonic() - self.hist[-1][0]:.1f}s"
        d.text((46, self.y0 + 34), dur, fill=SUB, font=app.font_t)
        # 右: 数と最後の長さ
        x = 128
        d.text((x, self.y0), "断線探し (離れたら鳴る)" if self.find_break else "導通で鳴る", fill=YEL, font=app.font_t)
        d.text((x, self.y0 + 14), f"接触 {self.n_touch}回", fill=FG, font=app.font_s)
        d.text((x + 90, self.y0 + 14), f"瞬間 {self.n_glitch}回", fill=WARN if self.n_glitch else SUB, font=app.font_s)
        if self.last_dur is not None:
            ld = self.last_dur
            d.text((x, self.y0 + 31), "直前の長さ " + (f"{ld * 1000:.1f}ms" if ld < 1 else f"{ld:.2f}s"),
                   fill=SUB, font=app.font_t)
        d.text((x, self.y0 + 45), "約15kΩ以下で導通 (1kΩ込み)", fill=(90, 98, 115), font=app.font_t)
        # 波形 (直近10秒)
        gx0, gy0, gx1, gy1 = 4, self.y0 + 66, LCD_W - 4, self.y0 + 84
        d.rectangle((gx0, gy0, gx1, gy1), outline=(40, 46, 60))
        now = time.monotonic()
        pts = [(t, c) for t, c in self.hist if now - t < self.SPAN]
        prev = [c for t, c in self.hist if now - t >= self.SPAN]
        level = prev[-1] if prev else (pts[0][1] if pts else bool(self.conn))
        lx = gx0 + 1

        def yv(c):
            return gy0 + 3 if c else gy1 - 3
        for t, c in pts + [(now, None)]:
            x2 = gx1 - 1 - (now - t) / self.SPAN * (gx1 - gx0 - 2)
            d.line((lx, yv(level), x2, yv(level)), fill=ACC if level else SUB, width=2)
            if c is not None:
                d.line((x2, yv(level), x2, yv(c)), fill=FG, width=1)
                level, lx = c, x2
        d.text((gx0 + 3, gy0 + 3), "10秒", fill=(80, 88, 104), font=app.font_t)
        self.box.draw(app, d, 4, gy1 + 3, LCD_W - 4, BY1, lh=12)


VIEWS = {"serial": SerialView, "ble": BleView, "nfc": NfcView, "midi": MidiView, "i2c": I2cView, "ir": IrView,
         "test": TestView}


# ================================================================ app
class App:
    HEX_R = 22
    POS = [(23, 44), (64, 44), (105, 44), (146, 44), (43, 80), (84, 80), (125, 80)]   # 上4つ + 下3つ
    ROWS = [[0, 1, 2, 3], [4, 5, 6]]

    def __init__(self, fb, keys, sim=False, backends=None, debug=False):
        self.fb, self.keys, self.sim = fb, keys, sim
        self.set_debug(debug, save=False)
        self.backends = backends or {}
        self.font = find_font(14)
        self.font_s = find_font(12)
        self.font_t = find_font(10)
        self.font_bs = find_font(11, bold=True)
        self.font_big = find_font(16, bold=True)
        self.font_hex = find_font(10, bold=True)
        self.mono = find_mono(10)
        self.mono_big = find_mono(13)
        self.honey = honeycomb_bg()
        self.sel = 0
        self.view = None
        self.toast = ("", 0.0)
        self.det = {}
        self.next_det = 0.0
        self._home = None
        self._home_key = None

    def backend(self, name):
        return self.backends.get(name) or getattr(B, name)

    def say(self, msg, sec=2.5):
        self.toast = (msg, time.time() + sec)

    # ---- 文字
    def mtext(self, d, xy, text, col, big=False):
        """データ用: ASCII は等幅、日本語が混ざる行は日本語フォント"""
        if any(ord(ch) > 126 for ch in text):
            d.text((xy[0], xy[1] - 1), text, fill=col, font=self.font_t)
        else:
            d.text(xy, text, fill=col, font=self.mono_big if big else self.mono)

    def fit(self, d, xy, text, w, font, col):
        text = str(text)
        if font.getlength(text) > w:
            while text and font.getlength(text + "…") > w:
                text = text[:-1]
            text += "…"
        d.text(xy, text, fill=col, font=font)

    # ---- ホーム
    def detect(self):
        if time.time() < self.next_det:
            return False
        self.next_det = time.time() + 3
        try:
            new = self.backends["detect_all"]() if "detect_all" in self.backends else B.detect_all()
        except Exception as e:
            if not getattr(self, "_det_err", False):          # 同じ失敗を毎回書かない
                self._det_err = True
                print(crash_report("detect", None, e), file=sys.stderr, flush=True)
            return False
        changed = new != self.det
        self.det = new
        return changed

    def draw_home(self):
        key = (self.sel, json.dumps(self.det, ensure_ascii=False, sort_keys=True))
        if self._home_key == key:
            return self._home.copy()
        img = self.honey.copy()
        d = ImageDraw.Draw(img)
        for i, (k, name, _) in enumerate(MODS):
            cx, cy = self.POS[i]
            r = self.HEX_R
            on = i == self.sel
            pts = hexpts(cx, cy, r)
            d.polygon(pts, fill=(30, 22, 46) if on else (18, 21, 29))
            if on:
                glow_hex(img, cx, cy, r, ACC)
                d = ImageDraw.Draw(img)
            else:
                d.polygon(pts, outline=(44, 50, 64), width=2)
            lab, ok, _ = self.det.get(k, ("…", False, []))
            f = self.font_hex
            d.text((cx - f.getlength(name) / 2, cy - 14), name, fill=FG if on else SUB, font=f)
            ft = self.font_t
            while lab and ft.getlength(lab) > 2 * r - 8:
                lab = lab[:-1]
            d.text((cx - ft.getlength(lab) / 2, cy + 1), lab, fill=ACC if ok else NA, font=ft)
        # 右: 選んだ機能の説明と準備状況
        k, name, desc = MODS[self.sel]
        x0 = 176
        d.rounded_rectangle((x0 - 6, TOP_H + 3, LCD_W - 3, LCD_H - BOT_H - 3), 6, fill=(16, 19, 27),
                            outline=(34, 40, 52))
        d.text((x0, TOP_H + 5), f"{self.sel + 1} {name}", fill=ACC, font=self.font_big)
        self.fit(d, (x0, TOP_H + 26), desc, LCD_W - x0 - 8, self.font_t, FG)
        _, ok, lines = self.det.get(k, ("", False, []))
        for i, t in enumerate(lines[:5]):
            self.fit(d, (x0, TOP_H + 44 + i * 14), t, LCD_W - x0 - 8, self.font_t, SUB if ok else WARN)
        # 下: ロゴ的な一言
        d.text((6, 118), "なんでも覗く", fill=FG, font=self.font_bs)
        d.text((6, 133), f"ログ: ~/hexaprobe-logs   v{VERSION}", fill=(90, 98, 115), font=self.font_t)
        self._home, self._home_key = img, key
        return img.copy()

    def move(self, act):
        n = len(MODS)
        row = 0 if self.sel in self.ROWS[0] else 1
        r = self.ROWS[row]
        col = r.index(self.sel)
        if act == "LEFT":
            self.sel = r[(col - 1) % len(r)]
        elif act == "RIGHT":
            self.sel = r[(col + 1) % len(r)]
        elif act in ("UP", "DOWN"):
            other = self.ROWS[1 - row]
            self.sel = other[min(col, len(other) - 1)]
        elif act == "TAB":
            self.sel = (self.sel + 1) % n

    # ---- 画面全体
    def frame(self):
        if self.view is None:
            img = self.draw_home()
        else:
            img = Image.new("RGB", (LCD_W, LCD_H), BG)
            if not self.view.broken:
                try:
                    st = self.view.link()
                    self.view.y0 = BY0 + 14 if st else BY0
                    self.view.draw(img, ImageDraw.Draw(img))
                    if st:
                        self.draw_link(ImageDraw.Draw(img), st)
                except Exception as e:
                    self.crash("draw", e)
                    img = Image.new("RGB", (LCD_W, LCD_H), BG)
            if self.view.broken:
                self.draw_broken(img)
        return self.chrome(img)

    # ---- 落ちた時: 記録中のログを閉じて保存 → 報告を app.log と crash-*.log へ → その画面だけ止める
    def crash(self, phase, e):
        v = self.view
        rep = crash_report(phase, v, e)
        print(rep, file=sys.stderr, flush=True)
        path = None
        try:
            os.makedirs(LOGDIR, exist_ok=True)
            path = os.path.join(LOGDIR, f"crash-{v.key if v else 'home'}-{time.strftime('%Y%m%d-%H%M%S')}.log")
            with open(path, "w", encoding="utf-8") as f:
                f.write(rep + "\n")
        except OSError:
            path = None
        if v is not None:
            if v.rec:
                v.log(f"!! {phase} で落ちました: {type(e).__name__}: {e}")
                if path:
                    v.log(f"!! 詳しくは {path}")
            try:
                v.leave()                                    # ログを閉じて保存、機器も手放す
            except Exception as e2:
                print("leave failed:", e2, file=sys.stderr, flush=True)
            v.broken = (f"{type(e).__name__}: {e}", path)
        self.say("エラーで止めました。ログは保存済み", 4)

    def draw_broken(self, img):
        d = ImageDraw.Draw(img)
        msg, path = self.view.broken
        d.rounded_rectangle((6, BY0 + 2, LCD_W - 6, BY1 - 2), 8, fill=(40, 18, 24), outline=REC, width=2)
        d.text((16, BY0 + 8), "この画面でエラーが起きました", fill=REC, font=self.font)
        self.fit(d, (16, BY0 + 30), msg, LCD_W - 32, self.font_t, FG)
        d.text((16, BY0 + 50), "記録中のログは閉じて保存しました", fill=SUB, font=self.font_t)
        if path:
            self.fit(d, (16, BY0 + 64), path.replace(os.path.expanduser("~"), "~"), LCD_W - 32, self.font_t, YEL)
        d.text((16, BY0 + 78), "詳細: ~/.local/share/hexaprobe/app.log", fill=SUB, font=self.font_t)
        d.text((16, BY0 + 92), "ESC でホームへ (他の機能は使えます)", fill=FG, font=self.font_s)

    def tick_error(self, e):
        """tick のエラーは一時的なことが多いので画面は続ける。同じ文は最初の1回だけ記録、30回で止める"""
        v = self.view
        k = f"{type(e).__name__}: {e}"
        n = v.errors.get(k, 0) + 1
        v.errors[k] = n
        if n == 1:
            print(crash_report("tick", v, e), file=sys.stderr, flush=True)
            v.log(f"!! tick エラー: {k}")
            self.say(f"エラー: {e}", 4)
        if n >= 30:
            self.crash("tick (30回)", e)

    # ---- デバッグ (生ログ)
    def set_debug(self, on, save=True):
        self.debug = on
        B.RAW_DIR = LOGDIR if on else None
        if save and not self.sim:
            try:
                if on:
                    os.makedirs(CFGDIR, exist_ok=True)
                    open(DEBUG_FLAG, "w").close()
                elif os.path.exists(DEBUG_FLAG):
                    os.remove(DEBUG_FLAG)
            except OSError:
                pass

    def draw_link(self, d, st):
        """本文の上の帯: [IN] ● 受信中 … (色で状態、塗りの丸 = 今届いている)"""
        tag, col, txt, lit = st
        y = BY0
        d.rectangle((4, y, LCD_W - 4, y + 11), fill=(col[0] // 6, col[1] // 6, col[2] // 6))
        tw = int(self.font_t.getlength(tag)) + 6
        d.rectangle((4, y, 4 + tw, y + 11), fill=(col[0] // 3, col[1] // 3, col[2] // 3))
        d.text((7, y - 1), tag, fill=(235, 238, 245), font=self.font_t)
        x = 4 + tw + 4
        if lit:
            d.ellipse((x, y + 2, x + 7, y + 9), fill=col)
        else:
            d.ellipse((x, y + 2, x + 7, y + 9), outline=col)
        self.fit(d, (x + 11, y - 1), txt, LCD_W - 8 - (x + 11), self.font_t, col)

    def link_sig(self):
        try:
            st = self.view.link() if (self.view and not self.view.broken) else None
        except Exception:
            return None
        return (st[0], st[2], st[3]) if st else None

    def chrome(self, img):
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, LCD_W, TOP_H - 1), fill=(0, 0, 0))
        title = "HEXA PROBE" if self.view is None else f"PROBE › {self.view.name}"
        d.text((5, 1), title, fill=ACC, font=self.font_bs)
        x = 5 + self.font_bs.getlength(title) + 8
        if self.view is not None and self.view.rec:
            d.ellipse((x, 5, x + 7, 12), fill=REC)
            d.text((x + 10, 3), "REC", fill=REC, font=self.font_t)
            x += 36
        if self.debug:
            d.text((x, 3), "DBG", fill=YEL, font=self.font_t)
            x += 26
        st = (self.view.status() if not self.view.broken else "停止") if self.view else "ENTER で開く"
        self.fit(d, (max(x, LCD_W - 4 - self.font_t.getlength(st)), 3), st, LCD_W - 4 - x, self.font_t, SUB)
        d.rectangle((0, LCD_H - BOT_H, LCD_W, LCD_H), fill=(0, 0, 0))
        if self.view is None:
            hp = "FXZC:選ぶ 1-7:直接 ENTER:開く D:デバッグ ESC:終了"
        elif self.view.broken:
            hp = "ESC:ホームへ"
        else:
            hp = self.view.help()
        self.fit(d, (4, LCD_H - BOT_H + 2), hp, LCD_W - 8, self.font_t, (210, 210, 210))
        msg, until = self.toast
        if msg and time.time() < until:
            f = self.font_t
            w = min(int(f.getlength(msg)) + 16, LCD_W - 8)
            yy = LCD_H - BOT_H - 20
            d.rounded_rectangle(((LCD_W - w) // 2, yy, (LCD_W + w) // 2, yy + 17), 7, fill=(44, 28, 80),
                                outline=ACC)
            self.fit(d, ((LCD_W - w) // 2 + 8, yy + 2), msg, w - 14, f, (255, 255, 255))
        return img

    def confirm_quit(self, base):
        img = Image.blend(base, Image.new("RGB", base.size), 0.65)
        d = ImageDraw.Draw(img)
        x0, y0, x1, y1 = 40, 42, LCD_W - 40, LCD_H - 38
        d.rounded_rectangle((x0, y0, x1, y1), 8, fill=(26, 30, 38), outline=ACC, width=2)
        for i, (txt, font, col) in enumerate([("HEXA PROBE を終了しますか?", self.font, FG),
                                              ("ログは ~/hexaprobe-logs に残ります", self.font_t, SUB),
                                              ("ENTER: 終了    ESC: 戻る", self.font_s, ACC)]):
            d.text(((LCD_W - font.getlength(txt)) / 2, y0 + 12 + i * 22), txt, fill=col, font=font)
        self.fb.show(img)
        self.keys.flush(0.2)
        while True:
            for kind, val in self.keys.poll(0.5):
                self.keys.flush(0.1)
                return kind == "ACT" and val == "ENTER"

    def open_view(self, i):
        self.sel = i
        self.view = VIEWS[MODS[i][0]](self)
        try:
            self.view.enter()
        except Exception as e:
            self.crash("enter", e)

    def close_view(self):
        try:
            self.view.leave()
        except Exception as e:
            print("leave failed:", e, flush=True)
        self.view = None
        self.next_det = 0

    def run(self):
        self.keys.flush(0.4)
        dirty, last_draw = True, 0.0
        try:
            while True:
                if self.view is None:
                    dirty |= self.detect()
                elif not self.view.broken:
                    try:
                        dirty |= bool(self.view.tick())
                    except Exception as e:
                        self.tick_error(e)
                        dirty = True
                    sig = self.link_sig()                  # 帯の文字 (秒数など) が変わったら描き直す
                    if sig != getattr(self, "_link_sig", None):
                        self._link_sig, dirty = sig, True
                now = time.time()
                toast_on = self.toast[1] > now - 0.5
                if (dirty or toast_on) and now - last_draw > 0.12:
                    self.fb.show(self.frame())
                    last_draw, dirty = now, False
                self.keys.text_mode = bool(self.view is not None and getattr(self.view, "typing", False))
                for kind, val in self.keys.poll(0.05):
                    dirty = True
                    if self.view is not None:
                        if self.view.broken:
                            if val == "ESC":
                                self.close_view()
                            continue
                        try:
                            if self.view.on_key(kind, val) == "back":
                                self.close_view()
                        except Exception as e:
                            self.crash(f"key {val}", e)
                        continue
                    if val == "ESC":
                        if self.confirm_quit(self.frame()):
                            return "ESC"
                    elif val == "ENTER":
                        self.open_view(self.sel)
                    elif kind == "ACT":
                        self.move(val)
                    elif kind == "CHAR" and val in "1234567"[:len(MODS)]:
                        self.sel = int(val) - 1
                        self.open_view(self.sel)
                    elif kind == "CHAR" and val == "d":
                        self.set_debug(not self.debug)
                        self.say("デバッグ ON: 生データを ~/hexaprobe-logs/raw-*.log に残します" if self.debug
                                 else "デバッグ OFF", 4)
                    elif kind == "CHAR" and val == "q":
                        return "q"
        finally:
            if self.view is not None:
                self.close_view()


# ================================================================ launcher (HEXA CLIP / POWER と同じ)
def launcher_pids():
    pids = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            cmd = open(f"/proc/{d}/cmdline", "rb").read()
        except OSError:
            continue
        if b"M5CardputerZero-APPLaunch" in cmd:
            pids.append(int(d))
    return pids


def signal_launcher(sig):
    for pid in launcher_pids():
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


# ================================================================ PC 用シミュレーション
class SimFB:
    def __init__(self, outdir):
        self.outdir, self.img = outdir, None
        os.makedirs(outdir, exist_ok=True)

    def show(self, img):
        self.img = img.copy()

    def snap(self, name):
        self.img.resize((LCD_W * 2, LCD_H * 2), Image.NEAREST).save(os.path.join(self.outdir, name))

    def clear(self):
        pass


class SimKeys:
    """台本どおりにキーを押す: [(待つ秒, ('ACT','ENTER')) or (待つ秒, ('SNAP','name.png'))]"""

    def __init__(self, script, fb, app_ref):
        self.script, self.fb, self.t, self.app_ref = list(script), fb, time.time(), app_ref

    def poll(self, timeout=0.0):
        time.sleep(min(timeout, 0.05))
        out = []
        while self.script and time.time() - self.t >= self.script[0][0]:
            _, ev = self.script.pop(0)
            self.t = time.time()
            if ev[0] == "SNAP":
                app = self.app_ref[0]
                self.fb.show(app.frame())             # 最新の状態で撮る
                self.fb.snap(ev[1])
            else:
                out.append(ev)
                break
        if not self.script and not out:                 # 台本が終わったら、機能画面なら戻ってから終了
            app = self.app_ref[0]
            out.append(("ACT", "ESC") if app and app.view else ("CHAR", "q"))
        return out

    def flush(self, sec=0):
        pass


def sim_detect():
    return {"serial": ("2個", True, ["ttyUSB0  CP2102N USB to UART  10c4:ea60",
                                     "Grove UART  serial0 → ttyS0"]),
            "ble": ("OK", True, ["ENTER でスキャン開始", "電波の強い順に並びます"]),
            "nfc": ("OK", True, ["リーダー: RC-S380", "nfcpy: ~/nfc"]),
            "midi": ("2系統", True, ["UMONE  USB MIDI  midiC1D0", "Grove UART  Unit MIDI (31250bps)"]),
            "i2c": ("bus1", True, ["バス: i2c-1", "Grove: UART  (画面の G で I2C に)", "Grove の電源は 設定 > ExtPort"]),
            "ir": ("未設定", False, ["受信機がまだ有効になっていません", "sh install.sh --ir → 再起動"]),
            "test": ("G22", True, ["読み方: /dev/gpiochip0 line 22", "ﾃｽﾄ線: G22 →1kΩ→ / GND",
                                   "電源を切った回路だけ!"])}


def run_sim(outdir):
    import shutil
    shutil.rmtree("/tmp/hexaprobe-sim", ignore_errors=True)
    B.list_serial_ports = lambda: [("ttyUSB0", "CP2102N USB to UART  10c4:ea60", "/dev/ttyUSB0"),
                                   ("Grove UART", "serial0 → ttyS0  (黄=CPZ の受信 白=送信: 相手の TX→黄 RX→白)", "/dev/serial0")]
    B.list_midi_sources = lambda: [("UMONE", "USB MIDI  midiC1D0", ("raw", "/dev/snd/midiC1D0")),
                                   ("Grove UART", "Unit MIDI の MIDI IN など (31250bps)", ("uart", "/dev/serial0"))]
    backends = {"SerialReader": B.FakeSerial, "BleScanner": B.FakeBle, "NfcWorker": B.FakeNfc,
                "MidiReader": B.FakeMidi, "I2cScanner": B.FakeI2c, "IrReader": B.FakeIr, "ContinuityReader": B.FakeTest,
                "detect_all": sim_detect}
    fb = SimFB(outdir)
    A, C, S = (lambda v: ("ACT", v)), (lambda v: ("CHAR", v)), (lambda n: ("SNAP", n))
    script = [(0.6, S("01_home.png")), (0.1, A("RIGHT")), (0.3, S("02_home_ble.png")),
              # SERIAL
              (0.1, C("1")), (0.3, S("03_serial_pick.png")), (0.1, A("ENTER")), (2.6, S("04_serial.png")),
              (0.1, C("h")), (0.6, S("05_serial_hex.png")), (0.1, A("ESC")), (0.1, A("ESC")),
              # BLE
              (0.2, C("2")), (2.0, S("06_ble.png")), (0.1, A("ENTER")), (0.3, S("07_ble_detail.png")),
              (0.1, A("ESC")), (0.1, A("ESC")),
              # NFC
              (0.2, C("3")), (1.0, S("08_nfc.png")), (1.4, S("09_nfc2.png")), (0.1, A("DOWN")), (0.1, A("ENTER")),
              (0.3, S("10_nfc_detail.png")), (0.1, A("ESC")), (0.1, A("ESC")),
              # MIDI
              (0.2, C("4")), (0.2, A("ENTER")), (0.95, S("11_midi.png")), (1.0, S("12_midi_end.png")),
              (0.1, A("ESC")), (0.1, A("ESC")),
              # I2C
              (0.2, C("5")), (0.6, S("13_i2c.png")), (1.2, S("14_i2c_new.png")), (0.1, A("ESC")),
              # IR
              (0.2, C("6")), (2.4, S("15_ir.png")), (0.1, A("ENTER")),
              (0.3, S("16_ir_raw.png")), (0.1, A("ESC")),
              (0.1, C("s")), (0.2, S("16a_ir_pick.png")), (0.1, A("ENTER")), (0.1, C("A")), (0.1, C("i")),
              (0.1, C("r")), (0.2, S("16b_ir_group.png")), (0.1, A("ENTER")), (0.1, A("BS")), (0.1, A("BS")),
              (0.1, A("BS")), (0.1, A("BS")), (0.1, A("BS")), (0.2, S("16c_ir_name.png")), (0.1, A("ENTER")),
              (0.1, A("DOWN")), (0.1, C("s")), (0.1, A("ENTER")), (0.1, A("ENTER")),
              (0.1, A("TAB")), (0.3, S("16d_ir_lib.png")), (0.1, A("ENTER")), (0.1, A("ENTER")),
              (0.1, S("16e_ir_send.png")), (0.1, C("n")), (0.1, A("BS")), (0.1, C("O")), (0.1, C("N")),
              (0.1, A("ENTER")), (0.6, S("16f_ir_renamed.png")),
              (0.1, A("ESC")), (0.1, A("TAB")), (0.1, A("ESC")), (0.5, S("17_home_ir.png")),
              # TEST
              (0.1, A("RIGHT")), (0.3, S("18_home_test.png")), (0.1, A("ENTER")), (0.9, S("19_test_conn.png")),
              (2.9, S("20_test_glitch.png")), (0.1, C("t")), (0.4, S("21_test_break.png")), (0.1, A("ESC"))]
    ref = [None]
    keys = SimKeys(script, fb, ref)
    app = App(fb, keys, sim=True, backends=backends)
    ref[0] = app
    app.run()
    print("sim done:", outdir)


# ================================================================ main
def probe():
    """実機で白黒をつける: 各機能の準備状況 + 当たり外れのある環境 (権限 / pinctrl / gpio-ir / bluez)"""
    import shutil
    import subprocess

    def sh(cmd):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            return (p.returncode, (p.stdout + p.stderr).strip())
        except (OSError, subprocess.TimeoutExpired) as e:
            return (-1, str(e))
    print(f"HEXA PROBE {VERSION}  python {sys.version.split()[0]}")
    print("debug:", "ON" if os.path.exists(DEBUG_FLAG) else "OFF", f"({DEBUG_FLAG})")
    for k, (lab, ok, lines) in B.detect_all().items():
        print(f"[{'OK' if ok else '--'}] {k:6} {lab}")
        for ln in lines:
            print("         " + ln)
    print("\n--- 環境")
    groups = sh(["id", "-nG"])[1].split()
    need = ["video", "input", "i2c", "dialout", "gpio", "plugdev", "bluetooth"]
    print("groups:", " ".join(g if g in groups else f"[{g} なし]" for g in need))
    rc, out = sh(["pinctrl", "get", "4"]) if shutil.which("pinctrl") else (-1, "pinctrl がありません")
    print(f"pinctrl get 4 (sudo なし): rc={rc}  {out}")
    print("grove_mode():", B.grove_mode())
    print("lirc (受信に使う):", B.ir_device() or "なし",
          "/", " ".join(sorted(os.listdir("/sys/class/rc"))) if os.path.isdir("/sys/class/rc") else "rc なし")
    for d in sorted(glob.glob("/dev/lirc*")):
        f = B.lirc_features(d)
        print(f"  {d}: " + ("読めない" if f is None else
              f"features=0x{f:08X} 受信={'○' if f & B.LIRC_CAN_REC_MODE2 else '×'} 送信={'○' if f & 0x2 else '×'}"))
    if shutil.which("pinctrl"):
        print("pinctrl get 12 13 (IR 送信/受信):", " | ".join(sh(["pinctrl", "get", "12,13"])[1].splitlines()))
    for cfg in ("/boot/firmware/config.txt", "/boot/config.txt"):
        if os.path.exists(cfg):
            lines = [ln.strip() for ln in open(cfg) if "gpio-ir" in ln or "pwm" in ln]
            print(f"{cfg}: {lines or 'gpio-ir の行なし'}")
            break
    print("bluetoothctl:", sh(["bluetoothctl", "--version"])[1] if shutil.which("bluetoothctl") else "なし")
    print("bt_state (ある, ON):", B.bt_state())
    print("i2cdetect:", shutil.which("i2cdetect") or "なし", " buses:", B.list_i2c_buses())
    print("serial0:", os.path.realpath("/dev/serial0") if os.path.exists("/dev/serial0") else "なし")
    print("nfcpy:", B.nfc_python() or "なし")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--sim", metavar="OUTDIR")
    ap.add_argument("--no-pause", action="store_true", help="ランチャーを一時停止しない")
    ap.add_argument("--check-font", action="store_true")
    ap.add_argument("--debug", action="store_true", help="生データを ~/hexaprobe-logs/raw-*.log に残す")
    a = ap.parse_args()
    if a.check_font:
        find_font(12)
        print("font:", _FONT_FILE.get(False) or "見つかりません")
        raise SystemExit(0 if _FONT_FILE.get(False) else 1)
    if a.probe:
        return probe()
    if a.sim:
        return run_sim(a.sim)
    fb = FrameBuffer()
    keys = Keys(find_keyboard())
    paused = False
    if not a.no_pause and launcher_pids():
        signal_launcher(signal.SIGSTOP)
        paused = True
        for sg in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sg, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    reason = "unknown"
    try:
        print(f"HEXA PROBE {VERSION}", flush=True)
        reason = App(fb, keys, debug=a.debug or os.path.exists(DEBUG_FLAG)).run()
    except KeyboardInterrupt:
        reason = "Ctrl+C"
    except Exception:
        import traceback
        traceback.print_exc()
        reason = "error"
    finally:
        print("exit:", reason, flush=True)
        keys.close()
        fb.clear()
        if paused:
            signal_launcher(signal.SIGCONT)


if __name__ == "__main__":
    main()
