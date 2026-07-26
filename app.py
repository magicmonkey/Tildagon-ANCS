import app
import asyncio
import json
import sys
import ota
from app_components import clear_background
from tildagonos import tildagonos
from system.eventbus import eventbus
from system.patterndisplay.events import PatternDisable, PatternEnable
from system.scheduler.events import RequestForegroundPushEvent
from events.input import Buttons, BUTTON_TYPES
from events.custom import CustomEvent

_dir = __file__.rsplit("/", 1)[0] if "/" in __file__ else "."

ANCSClient = None
try:
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
    from ancs import ANCSClient
except Exception:
    pass

NUM_LEDS = 12
MAX_INBOX = 100

SETTINGS_PATH = _dir + "/app_filters.json"
SECRETS_PATH = _dir + "/ancs_secrets.json"

COLORS = [
    ("Red", (255, 0, 0)),
    ("Green", (0, 200, 0)),
    ("Blue", (0, 100, 255)),
    ("Yellow", (255, 200, 0)),
    ("Cyan", (0, 200, 200)),
    ("Purple", (200, 0, 255)),
    ("Orange", (255, 100, 0)),
    ("White", (200, 200, 200)),
]

# A=UP  B=RIGHT  C=CONFIRM  D=DOWN  E=LEFT  F=CANCEL

VIEW_FW_ERROR = -1
VIEW_INBOX = 0
VIEW_ALERT = 1
VIEW_APPS = 2
VIEW_DETAIL = 3
VIEW_FORGET = 4


def _short_name(app_id, filters=None):
    if filters and app_id in filters:
        custom = filters[app_id].get("name")
        if custom:
            return custom[:16]
    if not app_id:
        return "Unknown"
    parts = app_id.split(".")
    return parts[-1][:16] if parts else app_id[:16]


def _truncate(text, max_len):
    if not text:
        return ""
    if len(text) <= max_len:
        return text
    return text[:max_len - 2] + ".."


def _wrap(text, width):
    lines = []
    for paragraph in text.split("\n"):
        while paragraph:
            if len(paragraph) <= width:
                lines.append(paragraph)
                break
            idx = paragraph.rfind(" ", 0, width + 1)
            if idx <= 0:
                idx = width
            lines.append(paragraph[:idx].rstrip())
            paragraph = paragraph[idx:].lstrip()
            if len(lines) >= 8:
                return lines
    return lines


# Minimum firmware with the BLE bonding fix: 2.0.0-alpha.5
_FW_MIN = (2, 0, 0, ("alpha", "5"))


def _parse_version(s):
    """(major, minor, patch, prerelease_tuple) or None for a dev/custom build.
    Empty prerelease tuple = a final release (ranks above any prerelease)."""
    if not s:
        return None
    s = s.strip().lstrip("v")
    if "+" in s:                       # drop build metadata
        s = s.split("+", 1)[0]
    pre = ()
    if "-" in s:
        s, pre_s = s.split("-", 1)
        pre = tuple(pre_s.split("."))
    parts = s.split(".")
    if not parts or not parts[0].isdigit():
        return None                    # e.g. "HEAD-HASH-NOTFOUND"
    nums = [int(p) if p.isdigit() else 0 for p in parts[:3]]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2], pre)


def _pre_ge(a, b):
    """Semver prerelease precedence: True if a >= b. Empty tuple = release."""
    if not a:
        return True            # release (or equal-empty) >= anything
    if not b:
        return False           # b is release, a is a prerelease
    for x, y in zip(a, b):
        xd, yd = x.isdigit(), y.isdigit()
        if xd and yd:
            if int(x) != int(y):
                return int(x) > int(y)
        elif xd != yd:
            return not xd       # numeric identifiers rank below alphanumeric
        elif x != y:
            return x > y
    if len(a) != len(b):
        return len(a) > len(b)  # longer prerelease ranks higher
    return True                 # equal


def _firmware_ok(version_str):
    v = _parse_version(version_str)
    if v is None:
        return True             # unknown/dev build: don't nag
    if v[:3] != _FW_MIN[:3]:
        return v[:3] > _FW_MIN[:3]
    return _pre_ge(v[3], _FW_MIN[3])


class TildaANCSApp(app.App):
    def __init__(self):
        super().__init__()
        self.buttons = Buttons(self)
        self.view = VIEW_INBOX
        self.ble_status = "Starting..."
        self.ble_error = False

        self._load_settings()
        self._app_list = sorted(self.filters.keys())

        self.inbox = []
        self.current_alert = None
        self.flash_active = False

        self._notif_queue = []

        self.apps_idx = 0
        self.inbox_idx = 0
        self.detail_item = None

        self.ancs = None

        # Firmware version check (BLE bonding fix landed in 2.0.0-alpha.5).
        self.fw_version = None
        try:
            self.fw_version = ota.get_version()
        except Exception:
            self.fw_version = None
        self.fw_ok = _firmware_ok(self.fw_version)

    # ---- Persistence ----

    def _load_settings(self):
        try:
            with open(SETTINGS_PATH, "r") as f:
                data = json.load(f)
        except Exception:
            data = {}
        # Support old format (flat dict of app filters) and new format
        if "apps" in data:
            self.filters = data["apps"]
            self.open_mode = data.get("open_mode", False)
        else:
            self.filters = data
            self.open_mode = False

    def _save_settings(self):
        try:
            with open(SETTINGS_PATH, "w") as f:
                json.dump({"open_mode": self.open_mode, "apps": self.filters}, f)
        except Exception:
            pass

    # ---- ANCS callbacks ----

    def _on_notification(self, notif):
        self._notif_queue.append(notif)

    def _on_status(self, event_type, message):
        self.ble_status = message
        self.ble_error = event_type == "error"

    # ---- Notification processing ----

    def _process_notification(self, notif):
        if notif.get("event") != "added":
            return

        app_id = notif.get("app", "")

        if app_id and app_id not in self.filters:
            ci = len(self.filters) % len(COLORS)
            self.filters[app_id] = {"enabled": False, "color": ci}
            self._app_list = sorted(self.filters.keys())
            self._save_settings()

        self.inbox.insert(0, notif)
        if len(self.inbox) > MAX_INBOX:
            self.inbox = self.inbox[:MAX_INBOX]

        filt = self.filters.get(app_id, {})
        if not self.open_mode and not filt.get("enabled", False):
            return

        color_idx = filt.get("color", 0)
        self._start_flash(COLORS[color_idx % len(COLORS)][1])

        self.current_alert = notif
        self.view = VIEW_ALERT
        eventbus.emit(RequestForegroundPushEvent(self))

        eventbus.emit(CustomEvent(type="notification", data={
            "app":notif.get("app",""),
            "title":notif.get("title",""),
            "message":notif.get("message",""),
            "via":"ancs",
        }))

    # ---- LED control ----

    def _start_flash(self, color):
        eventbus.emit(PatternDisable())
        tildagonos.set_led_power(True)
        self.flash_active = True
        for i in range(1, NUM_LEDS + 1):
            tildagonos.leds[i] = color
        tildagonos.leds.write()

    def _stop_flash(self):
        if not self.flash_active:
            return
        for i in range(1, NUM_LEDS + 1):
            tildagonos.leds[i] = (0, 0, 0)
        tildagonos.leds.write()
        self.flash_active = False
        eventbus.emit(PatternEnable())

    # ---- Background ----

    def background_update(self, delta):
        if self.ancs:
            self.ancs.poll()
        while self._notif_queue:
            self._process_notification(self._notif_queue.pop(0))

    # ---- Lifecycle ----

    def update(self, delta):
        pass

    async def run(self, render_update):
        if not self.fw_ok:
            # The BLE bonding fix only exists in 2.0.0-alpha.5+.  The app can't
            # work without it, so show the error and exit on any button.
            self.view = VIEW_FW_ERROR
            await render_update()
            while True:
                for btn in ("CONFIRM", "CANCEL", "UP", "DOWN", "LEFT", "RIGHT"):
                    if self.buttons.get(BUTTON_TYPES[btn]):
                        self.buttons.clear()
                        self.minimise()
                        return
                await asyncio.sleep(0.05)
                await render_update()

        if ANCSClient is not None:
            try:
                self.ancs = ANCSClient(
                    on_notification=self._on_notification,
                    on_status=self._on_status,
                    secrets_path=SECRETS_PATH,
                )
                self.ancs.start()
            except Exception as e:
                self.ble_status = "BLE: %s" % str(e)[:20]
                self.ble_error = True
        else:
            self.ble_status = "BLE unavailable"
            self.ble_error = True

        await render_update()

        while True:
            if self.view == VIEW_INBOX:
                self._handle_inbox()
            elif self.view == VIEW_ALERT:
                self._handle_alert()
            elif self.view == VIEW_APPS:
                self._handle_apps()
            elif self.view == VIEW_DETAIL:
                self._handle_detail()
            elif self.view == VIEW_FORGET:
                self._handle_forget()

            await asyncio.sleep(0.05)
            await render_update()

    # ---- Button handlers ----

    def _handle_inbox(self):
        n = len(self.inbox)
        total = n + (1 if n > 0 else 0)
        if self.buttons.get(BUTTON_TYPES["UP"]):
            self.buttons.clear()
            self.inbox_idx = max(0, self.inbox_idx - 1)
        elif self.buttons.get(BUTTON_TYPES["DOWN"]):
            self.buttons.clear()
            if total > 0:
                self.inbox_idx = min(total - 1, self.inbox_idx + 1)
        elif self.buttons.get(BUTTON_TYPES["CONFIRM"]):
            self.buttons.clear()
            if n > 0 and self.inbox_idx == n:
                self.inbox = []
                self.inbox_idx = 0
            elif self.inbox_idx < n:
                self.detail_item = self.inbox[self.inbox_idx]
                self.view = VIEW_DETAIL
        elif self.buttons.get(BUTTON_TYPES["RIGHT"]):
            self.buttons.clear()
            self.view = VIEW_APPS
            self.apps_idx = 0
        elif self.buttons.get(BUTTON_TYPES["LEFT"]):
            self.buttons.clear()
            self.view = VIEW_FORGET
        elif self.buttons.get(BUTTON_TYPES["CANCEL"]):
            self.buttons.clear()
            self.minimise()

    def _handle_alert(self):
        for btn in ("CONFIRM", "CANCEL", "UP", "DOWN", "LEFT", "RIGHT"):
            if self.buttons.get(BUTTON_TYPES[btn]):
                self.buttons.clear()
                self._stop_flash()
                self.view = VIEW_INBOX
                return

    def _handle_apps(self):
        n = len(self._app_list)
        total = 1 + n  # open_mode row + app rows
        if self.buttons.get(BUTTON_TYPES["UP"]):
            self.buttons.clear()
            self.apps_idx = max(0, self.apps_idx - 1)
        elif self.buttons.get(BUTTON_TYPES["DOWN"]):
            self.buttons.clear()
            self.apps_idx = min(total - 1, self.apps_idx + 1)
        elif self.buttons.get(BUTTON_TYPES["CONFIRM"]):
            self.buttons.clear()
            if self.apps_idx == 0:
                self.open_mode = not self.open_mode
                self._save_settings()
            else:
                ai = self.apps_idx - 1
                if 0 <= ai < n:
                    app_id = self._app_list[ai]
                    self.filters[app_id]["enabled"] = not self.filters[app_id]["enabled"]
                    self._save_settings()
        elif self.buttons.get(BUTTON_TYPES["LEFT"]):
            self.buttons.clear()
            ai = self.apps_idx - 1
            if 0 <= ai < n:
                app_id = self._app_list[ai]
                ci = self.filters[app_id]["color"]
                self.filters[app_id]["color"] = (ci - 1) % len(COLORS)
                self._save_settings()
        elif self.buttons.get(BUTTON_TYPES["RIGHT"]):
            self.buttons.clear()
            ai = self.apps_idx - 1
            if 0 <= ai < n:
                app_id = self._app_list[ai]
                ci = self.filters[app_id]["color"]
                self.filters[app_id]["color"] = (ci + 1) % len(COLORS)
                self._save_settings()
        elif self.buttons.get(BUTTON_TYPES["CANCEL"]):
            self.buttons.clear()
            self.view = VIEW_INBOX

    def _handle_detail(self):
        for btn in ("CONFIRM", "CANCEL"):
            if self.buttons.get(BUTTON_TYPES[btn]):
                self.buttons.clear()
                self.view = VIEW_INBOX
                return

    def _handle_forget(self):
        if self.buttons.get(BUTTON_TYPES["CONFIRM"]):
            self.buttons.clear()
            if self.ancs:
                self.ancs.clear_bonds()
                self.ble_status = "Cleared, forget on phone"
                self.ble_error = False
            self.view = VIEW_INBOX
        elif self.buttons.get(BUTTON_TYPES["CANCEL"]):
            self.buttons.clear()
            self.view = VIEW_INBOX

    # ---- Drawing ----

    def draw(self, ctx):
        clear_background(ctx)
        if self.view == VIEW_FW_ERROR:
            self._draw_fw_error(ctx)
        elif self.view == VIEW_INBOX:
            self._draw_inbox(ctx)
        elif self.view == VIEW_ALERT:
            self._draw_alert(ctx)
        elif self.view == VIEW_APPS:
            self._draw_apps(ctx)
        elif self.view == VIEW_DETAIL:
            self._draw_detail(ctx)
        elif self.view == VIEW_FORGET:
            self._draw_forget(ctx)

    def _draw_inbox(self, ctx):
        ctx.save()
        ctx.text_align = ctx.CENTER

        # Status bar
        ctx.font_size = 10
        if self.ble_error:
            ctx.rgb(1.0, 0.3, 0.3)
        else:
            ctx.rgb(0.4, 0.4, 0.4)
        ctx.move_to(0, -78).text(_truncate(self.ble_status, 28))

        n = len(self.inbox)
        if n == 0:
            ctx.font_size = 18
            ctx.rgb(0.2, 0.7, 1.0)
            ctx.move_to(0, -20).text("ANCS")
            ctx.font_size = 12
            ctx.rgb(0.5, 0.5, 0.5)
            ctx.move_to(0, 8).text("No notifications")
        else:
            total = n + 1
            visible = 6
            scroll = max(0, min(self.inbox_idx - visible // 2, total - visible))
            y = -58
            for i in range(scroll, min(scroll + visible, total)):
                sel = i == self.inbox_idx
                ctx.font_size = 14 if sel else 12

                if i < n:
                    alert = self.inbox[i]
                    name = _short_name(alert.get("app", ""), self.filters)[:8]
                    title = _truncate(alert.get("title", ""), 14)
                    label = "%s: %s" % (name, title)
                else:
                    label = "[ Clear All ]"

                if sel:
                    ctx.rgb(1, 1, 0)
                elif i == n:
                    ctx.rgb(0.8, 0.3, 0.3)
                else:
                    ctx.rgb(0.6, 0.6, 0.6)

                prefix = "> " if sel else "  "
                ctx.move_to(0, y).text(prefix + _truncate(label, 24))
                y += 20

        ctx.font_size = 9
        ctx.rgb(0.3, 0.3, 0.3)
        ctx.move_to(0, 68).text("C:view B:apps E:forget")
        ctx.move_to(0, 80).text("F:back")

        ctx.restore()

    def _draw_alert(self, ctx):
        if not self.current_alert:
            return
        a = self.current_alert
        app_id = a.get("app", "")
        filt = self.filters.get(app_id, {})
        ci = filt.get("color", 0)
        cr, cg, cb = COLORS[ci % len(COLORS)][1]

        ctx.save()
        ctx.text_align = ctx.CENTER

        # App name
        ctx.font_size = 14
        ctx.rgb(cr / 255, cg / 255, cb / 255)
        ctx.move_to(0, -90).text(_short_name(app_id, self.filters))

        # Title
        ctx.font_size = 18
        ctx.rgb(1, 1, 1)
        ctx.move_to(0, -68).text(_truncate(a.get("title", ""), 20))

        # Message
        msg = a.get("message", "")
        lines = _wrap(msg, 30)
        ctx.font_size = 18
        ctx.rgb(0.8, 0.8, 0.8)
        y = -38
        for line in lines[:5]:
            ctx.move_to(0, y).text(line)
            y += 22

        ctx.font_size = 9
        ctx.rgb(0.3, 0.3, 0.3)
        ctx.move_to(0, 85).text("press any button")

        ctx.restore()

    def _draw_apps(self, ctx):
        ctx.save()
        ctx.text_align = ctx.CENTER

        ctx.font_size = 18
        ctx.rgb(0.2, 0.7, 1.0)
        ctx.move_to(0, -92).text("Apps")

        n = len(self._app_list)
        total = 1 + n  # open_mode + apps
        visible = 5
        scroll = max(0, min(self.apps_idx - visible // 2, total - visible))

        y = -58
        for i in range(scroll, min(scroll + visible, total)):
            sel = i == self.apps_idx
            prefix = "> " if sel else "  "

            if i == 0:
                # Open mode toggle
                ctx.font_size = 18
                tag = "ON" if self.open_mode else "--"
                label = "[%s] Open Mode" % tag
                if sel:
                    ctx.rgb(1, 1, 0)
                elif self.open_mode:
                    ctx.rgb(0.3, 0.8, 0.3)
                else:
                    ctx.rgb(0.5, 0.5, 0.5)
                ctx.move_to(0, y).text(prefix + label)
            else:
                ai = i - 1
                app_id = self._app_list[ai]
                filt = self.filters[app_id]
                enabled = filt.get("enabled", False)
                ci = filt.get("color", 0)
                cr, cg, cb = COLORS[ci % len(COLORS)][1]
                name = _short_name(app_id, self.filters)

                ctx.font_size = 18
                if sel:
                    ctx.rgb(1, 1, 0)
                elif self.open_mode or enabled:
                    ctx.rgb(0.7, 0.7, 0.7)
                else:
                    ctx.rgb(0.4, 0.4, 0.4)

                ctx.text_align = ctx.LEFT
                ctx.move_to(-55, y).text(_truncate(name, 14))
                ctx.text_align = ctx.CENTER

                # Coloured dot = enabled, hollow circle = disabled
                if enabled:
                    ctx.rgb(cr / 255, cg / 255, cb / 255)
                    ctx.arc(72, y - 5, 6, 0, 6.283, 1).fill()
                else:
                    ctx.rgb(0.4, 0.4, 0.4)
                    ctx.line_width = 1
                    ctx.arc(72, y - 5, 6, 0, 6.283, 1).stroke()

            y += 24

        ctx.font_size = 12
        ctx.rgb(0.3, 0.3, 0.3)
        ctx.move_to(0, 68).text("C:toggle  E/B:color")
        ctx.move_to(0, 82).text("F:back")

        ctx.restore()

    def _draw_detail(self, ctx):
        if not self.detail_item:
            return
        a = self.detail_item

        ctx.save()
        ctx.text_align = ctx.CENTER

        app_id = a.get("app", "")
        filt = self.filters.get(app_id, {})
        ci = filt.get("color", 0)
        cr, cg, cb = COLORS[ci % len(COLORS)][1]

        # App name
        ctx.font_size = 14
        ctx.rgb(cr / 255, cg / 255, cb / 255)
        ctx.move_to(0, -90).text(_short_name(app_id, self.filters))

        # Title
        ctx.font_size = 18
        ctx.rgb(1, 1, 1)
        ctx.move_to(0, -68).text(_truncate(a.get("title", ""), 20))

        # Message
        msg = a.get("message", "")
        lines = _wrap(msg, 30)
        ctx.font_size = 18
        ctx.rgb(0.8, 0.8, 0.8)
        y = -38
        for line in lines[:5]:
            ctx.move_to(0, y).text(line)
            y += 22

        ctx.font_size = 9
        ctx.rgb(0.3, 0.3, 0.3)
        ctx.move_to(0, 85).text("C/F:back")

        ctx.restore()

    def _draw_forget(self, ctx):
        ctx.save()
        ctx.text_align = ctx.CENTER

        ctx.font_size = 20
        ctx.rgb(1, 0.3, 0.3)
        ctx.move_to(0, -25).text("Forget phone?")

        ctx.font_size = 14
        ctx.rgb(0.6, 0.6, 0.6)
        ctx.move_to(0, 5).text("Clears saved pairing")

        ctx.font_size = 14
        ctx.rgb(0.3, 0.3, 0.3)
        ctx.move_to(0, 40).text("C:yes  F:no")

        ctx.restore()

    def _draw_fw_error(self, ctx):
        ctx.save()
        ctx.text_align = ctx.CENTER

        ctx.font_size = 22
        ctx.rgb(1, 0.3, 0.3)
        ctx.move_to(0, -60).text("Firmware too old")

        ctx.font_size = 13
        ctx.rgb(0.8, 0.8, 0.8)
        ctx.move_to(0, -30).text("BLE bonding needs")
        ctx.move_to(0, -13).text("firmware 2.0.0-alpha.5+")

        ctx.font_size = 12
        ctx.rgb(0.6, 0.6, 0.6)
        ctx.move_to(0, 12).text("Installed: " + _truncate(self.fw_version or "?", 18))

        ctx.font_size = 12
        ctx.rgb(0.6, 0.6, 0.6)
        ctx.move_to(0, 40).text("Update the badge, then")
        ctx.move_to(0, 56).text("reopen this app")

        ctx.font_size = 10
        ctx.rgb(0.3, 0.3, 0.3)
        ctx.move_to(0, 82).text("press any button to exit")

        ctx.restore()


__app_export__ = TildaANCSApp
