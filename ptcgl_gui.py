"""
Full Bench -- desktop GUI.

Tabs:
  My stats   record and splits, filterable by which deck you played
  Matches    every match, click one to see the cards both players showed
  Decks      your decks and matchup breakdown
  Activity   live status of the two watchers

Both decks are detected from the battle log -- nothing to type in.
"""

import json
import queue
import sqlite3
import os
import sys
import threading
import time
import tkinter as tk
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from tkinter import ttk, messagebox

from look import num, semi, ui

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

MAC = sys.platform == "darwin"
DEVICE = "Mac" if MAC else "PC"       # "safe on this PC"

APP_NAME = "Full Bench"
try:
    from version import VERSION, CHANGELOG, DONATE_URL, DONATE_LABEL
except ImportError:
    VERSION, CHANGELOG, DONATE_URL, DONATE_LABEL = "0.0.0", [], "", ""
try:
    from version import DISCORD_URL
except ImportError:
    DISCORD_URL = ""
DB_PATH = Path.home() / "ptcgl_matches.db"

# A computer that's never had the app: no settings and no games yet,
# checked before this start makes either.
try:
    import settings as _settings_for_first_run
    FIRST_RUN = not (_settings_for_first_run.SETTINGS_PATH.exists() or DB_PATH.exists())
except Exception:
    FIRST_RUN = False

# The same look as fullbench.gg: ink on paper with thin lines, the navy
# kept for the bar across the top (the logo sits on it), and yellow saved
# for the few things that matter -- Sign in, an update, a selected row.
# Winning is blue and losing orange, a pair colour-blind players can tell
# apart (green and red are the pair they can't).
SURFACE = "#f6f5f1"       # window background: paper
PANEL = "#ffffff"         # cards, fields, tables: white on the paper
LINE = "#e2dfd5"          # borders and dividers
TEXT = "#15140f"          # body text: ink
MUTED = "#6a6558"         # secondary text (passes on paper and on white)
HEADER = "#1a2d68"        # the navy bar across the top
HEADER_FG = "#f7f8fc"     # text on that bar
ACCENT = "#f5c518"        # yellow -- Sign in, updates, the selected row
ACCENT_DK = "#d9ab0f"
SELECT = "#fbe7a1"        # a selected row: yellow, like a highlighter
INK = "#15140f"           # the selected tab and the main buttons
INK_HI = "#3a372f"        # those under the pointer
HOVER = "#efede6"         # a plain button under the pointer
WIN = "#1d5fd1"           # winning, and things that went right
LOSS = "#c2410c"          # losing
RED = LOSS                # warnings and problems
CONSOLE = "#ffffff"       # Activity log
CONSOLE_FG = "#3d3a33"


def _asset(name):
    """Asset path that works from source and inside a PyInstaller exe."""
    base = Path(getattr(sys, "_MEIPASS", HERE))
    p = base / name
    return p if p.exists() else HERE / name


# ----------------------------------------------------------------- data

_migrated = False


def _ensure_migrated():
    """Upgrade an older database the first time the GUI touches it."""
    global _migrated
    if _migrated or not DB_PATH.exists():
        return
    _migrated = True
    try:
        import ptcgl_tracker
        c = sqlite3.connect(DB_PATH)
        ptcgl_tracker.migrate(c, verbose=False)
        c.close()
    except Exception:
        pass


def q(sql, args=()):
    if not DB_PATH.exists():
        return []
    _ensure_migrated()
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        c.close()


def _col(row, name):
    """Read a column that may not exist yet in an older database file."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def execute(sql, args=()):
    if not DB_PATH.exists():
        return 0
    _ensure_migrated()
    c = sqlite3.connect(DB_PATH)
    try:
        cur = c.execute(sql, args)
        c.commit()
        return cur.rowcount
    finally:
        c.close()


def decks_used():
    rows = q(f"SELECT DISTINCT deck_label FROM matches "
             f"WHERE {NOT_EXCLUDED} AND deck_label IS NOT NULL "
             f"ORDER BY deck_label")
    return [r["deck_label"] for r in rows]


# Matches flagged as not-a-game are kept but never counted. COALESCE
# because older rows predate the column.
NOT_EXCLUDED = "COALESCE(excluded,'') = ''"


def match_rows(deck=None, include_excluded=False):
    """
    Matches, optionally narrowed to one deck.

    Excluded matches are left out of every statistic but still listed in
    the Matches tab, so an ignored game is visible rather than vanished.
    """
    where = "1=1" if include_excluded else NOT_EXCLUDED
    if deck and deck != "All decks":
        return q(f"SELECT * FROM matches WHERE {where} AND deck_label = ?",
                 (deck,))
    return q(f"SELECT * FROM matches WHERE {where}")


def stats(deck=None):
    """Aggregate stats, optionally restricted to one deck."""
    rows = match_rows(deck)

    d = {"n": len(rows), "w": 0, "l": 0, "first": [0, 0], "second": [0, 0],
         "turns": [], "prizediff": [], "recent": [],
         "my_mull": [], "opp_mull": [], "my_mdraw": [], "opp_mdraw": []}
    for r in rows:
        if r["result"] == "win":
            d["w"] += 1
        elif r["result"] == "loss":
            d["l"] += 1
        if r["result"] in ("win", "loss"):
            k = "first" if r["went_first"] == 1 else (
                "second" if r["went_first"] == 0 else None)
            if k:
                d[k][0] += 1
                d[k][1] += (r["result"] == "win")
        if r["turns"]:
            d["turns"].append(r["turns"])
        if (r["player_prizes_taken"] is not None
                and r["opponent_prizes_taken"] is not None):
            d["prizediff"].append(
                r["player_prizes_taken"] - r["opponent_prizes_taken"])
        for key, col in (("my_mull", "player_mulligans"),
                         ("opp_mull", "opponent_mulligans"),
                         ("my_mdraw", "player_mulligan_draws"),
                         ("opp_mdraw", "opponent_mulligan_draws")):
            v = _col(r, col)
            if v is not None:
                d[key].append(v)
    d["recent"] = [r["result"] for r in rows[-12:]]
    return d


def pct(w, n):
    return f"{100.0*w/n:.1f}%" if n else "--"


def avg(xs):
    return sum(xs) / len(xs) if xs else None


# ----------------------------------------------------------------- app

# How long after opening the app it syncs, once the window is up and the
# update check has had its turn.
SYNC_AT_START_MS = 2500


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {VERSION}")
        if MAC:
            # Tk on a Mac counts 72 points to the inch, Windows 96; without
            # this every font is a quarter smaller against the same layout
            self.tk.call("tk", "scaling", 96 / 72)
        self.geometry("1120x730")
        self.minsize(960, 620)
        self.configure(bg=SURFACE)

        try:
            ico = _asset("icon.ico")
            if MAC:
                # the built app has its own icon; from source, the Dock
                # would show Python's
                if not getattr(sys, "frozen", False):
                    self._dock_icon = tk.PhotoImage(
                        file=str(_asset("logo_small.png")))
                    self.iconphoto(True, self._dock_icon)
            elif ico.exists():
                # default=: every window the app opens (the update prompt,
                # a battle log) gets it too, not Tk's feather
                self.iconbitmap(str(ico), default=str(ico))
        except Exception:
            pass
        # Tk gives Windows the 16px frame for everything, which the
        # taskbar stretches; replace it once the window exists -- and
        # again each time it's put on screen, because with default= above
        # Tk hands its own 16px icon to the window as it first appears,
        # which can be after this first try (1.37's blurry taskbar icon).
        self.after(50, self._native_icon)
        self.bind("<Map>", lambda e: e.widget is self and self.after(
            10, self._native_icon), add="+")
        try:
            # Tk 9 (a Mac's) sends two-finger trackpad scrolling as its
            # own event; older Tk doesn't know it, and that's fine
            self.bind_all("<TouchpadScroll>", self._touchpad, add="+")
        except tk.TclError:
            pass

        self.log_q = queue.Queue()
        # Changes to the window asked for by the watcher threads. They go
        # through this queue rather than self.after: from another thread,
        # after() waits until the window gets round to it, and a capture
        # must never wait on the window -- Continue is uncovered meanwhile.
        self.ui_q = queue.Queue()
        self.stop_evt = None
        self.logo_img = None
        self.missed = 0
        self._asked = False         # the capture asked for a copy by hand
        self._detail_id = None
        self._game_up = False

        import settings as settings_mod
        self.settings_mod = settings_mod
        self.cfg = settings_mod.load()
        if FIRST_RUN and not self.cfg.get("opened_sent"):
            # counted once, when it can reach fullbench.gg (_sync_at_start)
            self.cfg["opened_pending"] = True
            settings_mod.save(self.cfg)

        # A new install on Windows starts with Windows, minimised by the
        # clock, so the app is already running when a game is played: a
        # player who forgets to open it has nothing saved, and that looks
        # like them giving up on Full Bench. Only on a computer that's
        # never had the app (people who have it keep their settings), only
        # the installed app (not run from source), and not this first time
        # it opens, which shows the window as always. All three are in
        # Settings to turn off.
        self._just_set_startup = False
        if (FIRST_RUN and not MAC and getattr(sys, "frozen", False)
                and not self.cfg.get("startup_default_done")):
            self.cfg["startup_default_done"] = True
            try:
                ok, _msg = settings_mod.set_startup(True)
            except Exception:
                ok = False
            if ok:
                self.cfg.update(start_with_windows=True, start_minimised=True,
                                minimise_to_tray=True)
                self._just_set_startup = True
            settings_mod.save(self.cfg)

        # the exe the last update replaced, if this is its first start
        try:
            import updater
            updater.cleanup_old()
        except Exception:
            pass
        if "--updated" in sys.argv:
            self.after(1500, lambda: self.log(f"updated to {VERSION}"))

        if MAC:
            self._mac_menu_bar_app()
        self._tray = None
        self._tray_bound = False
        if not MAC and self.cfg.get("minimise_to_tray"):
            self._tray_apply()

        try:
            # Only the shield over Continue. The full-width banner used to
            # sit across the top of the screen, which is exactly where the
            # battle log's copy icon is -- it was covering the button the
            # capture needs to click.
            from overlay import ClickShield
            self.shield = ClickShield(self)
            # a second one, over the Battle Log button once it's clicked
            self.log_cover = ClickShield(self, text="log opening\u2026")
        except Exception:
            self.shield = None
            self.log_cover = None
        try:
            from overlay import MatchToast
            self.toast = MatchToast(self)
        except Exception:
            self.toast = None
        # "copy the log yourself" -- shown if the automatic copy misses;
        # its Skip button ends the wait and uncovers Continue
        self.skip_evt = threading.Event()
        try:
            from overlay import ExportPrompt
            self.prompt = ExportPrompt(self, on_skip=self.skip_evt.set)
        except Exception:
            self.prompt = None
        # matches recorded before this point never get a pop-up
        self._last_local_id = self._max_local_id()

        self._style()
        self._build()
        self.refresh()
        self.after(300, self._drain_log)
        self.after(50, self._pump_ui)
        self._start_game_watch()
        if self._just_set_startup:
            self.after(1500, lambda: self.log(
                "Full Bench now starts when Windows does and waits by the "
                "clock, so every game is saved without opening it. Turn "
                "this off in Settings: Start with Windows, Start minimised "
                "and Minimise to the tray."))
        elif self.cfg.get("start_minimised"):
            if MAC:
                self.withdraw()        # opened again from the menu bar
            elif self._tray_shown():
                self.withdraw()        # opened again from the tray icon
            else:
                self.iconify()
        elif MAC:
            self.after(200, self._mac_show)
        self._update_info = None       # set when a newer build exists
        self._update_prompted = None   # (version, when) last shown
        self.after(4000, self._check_for_update)
        self.after(1500, self._reparse_if_needed)
        # the sign-in welcome, over the app until one of its two choices
        self._gate = None
        self._gate_done = False         # "continue without" this session
        self.after(900, self._maybe_gate)
        # catch up on anything a failed sync left behind: closing and
        # opening the app is the first thing most people try
        self.after(SYNC_AT_START_MS, self._sync_at_start)
        # "running today, signed in or not": once a day, checked hourly
        # since the app can stay open in the tray for days
        self.after(SYNC_AT_START_MS + 3000, self._report_alive)

    # ------------------------------------------------------------ Mac

    def _mac_menu_bar_app(self):
        """
        On a Mac, Full Bench is a menu-bar app: an icon at the top right of
        the screen, no Dock icon. That's the only kind of app macOS lets
        draw over a game played full screen, and the cover over Continue
        and the match pop-up have to show there. It has to be set before
        those windows are first shown, so it's done here, first thing.
        Closing the window hides it; the menu-bar icon opens it again or
        quits.
        """
        try:
            import mac_platform
            mac_platform.set_accessory(True)
            self._status_item = mac_platform.StatusItem(
                [("Open Full Bench", self._mac_show),
                 None,
                 ("Quit Full Bench", self._mac_quit)],
                icon_path=_asset("logo_small.png"))
        except Exception as e:
            # no menu-bar icon: stay an ordinary app with a Dock icon, so
            # it can still be found and quit (full screen won't get the
            # cover)
            print(f"[mac] menu bar icon unavailable: {e}")
            try:
                import mac_platform
                mac_platform.set_accessory(False)
            except Exception:
                pass
            self._status_item = None
            return
        self.protocol("WM_DELETE_WINDOW", self._mac_hide)
        self.createcommand("::tk::mac::Quit", self._mac_quit)

    def _mac_show(self):
        try:
            self.deiconify()
            self.lift()
            import mac_platform
            mac_platform.activate_self()
            self.focus_force()
        except Exception:
            pass

    def _mac_hide(self):
        """The window's close button: hide, keep tracking. The first time,
        say where it went."""
        self.withdraw()
        if not self.cfg.get("mac_menu_bar_told"):
            self.cfg["mac_menu_bar_told"] = True
            try:
                self.settings_mod.save(self.cfg)
            except Exception:
                pass
            try:
                from tkinter import messagebox
                self._mac_show()
                messagebox.showinfo(
                    APP_NAME,
                    "Full Bench is still running and keeps recording your "
                    "matches.\n\nIts icon is in the menu bar at the top "
                    "right of the screen. Click it to open Full Bench "
                    "again or to quit.", parent=self)
                self.withdraw()
            except Exception:
                pass

    def _mac_quit(self):
        try:
            if self.stop_evt:
                self.stop_evt.set()
        except Exception:
            pass
        try:
            if self._status_item is not None:
                self._status_item.remove()
        except Exception:
            pass
        self.destroy()

    # ---- Windows: minimise to the tray (Settings; off unless turned on)
    def _tray_shown(self):
        return self._tray is not None and self._tray.shown

    def _tray_apply(self):
        """Make the window follow the "Minimise to the tray" setting.
        False if it's on but this build can't show a tray icon."""
        if MAC:
            return True
        if not self.cfg.get("minimise_to_tray"):
            if self._tray is not None:
                self._tray.hide()
            self.protocol("WM_DELETE_WINDOW", self._tray_quit)
            if self.state() == "withdrawn":
                self._tray_open()
            return True
        if self._tray is None:
            import tray
            self._tray = tray.Tray(
                _asset("icon.ico"), APP_NAME, on_open=self._tray_open,
                on_quit=self._tray_quit, call=self.ui_q.put, log=self.log)
        if not self._tray.show():
            return False
        self.protocol("WM_DELETE_WINDOW", self._tray_hide)
        if not self._tray_bound:
            self.bind("<Unmap>", self._tray_minimised, add="+")
            self._tray_bound = True
        return True

    def _tray_minimised(self, event):
        """The minimise button: go to the tray instead of the taskbar."""
        if event.widget is not self or not self._tray_shown():
            return
        try:
            if self.state() == "iconic":
                self.after(0, self._tray_hide)
        except Exception:
            pass

    def _tray_hide(self):
        """Hide the window; Full Bench keeps recording. The first time,
        say where it went."""
        if not self._tray_shown():
            self.iconify()
            return
        self.withdraw()
        if not self.cfg.get("tray_told"):
            self.cfg["tray_told"] = True
            try:
                self.settings_mod.save(self.cfg)
            except Exception:
                pass
            self._tray.tell(
                "Full Bench is still running and keeps recording your "
                "matches. Click this icon to open it again, or right-click "
                "it to quit.")

    def _tray_open(self):
        try:
            self.deiconify()
            self.state("normal")
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def _tray_quit(self):
        try:
            if self.stop_evt:
                self.stop_evt.set()
        except Exception:
            pass
        try:
            if self._tray is not None:
                self._tray.hide()
        except Exception:
            pass
        self.destroy()

    def destroy(self):
        # however the app closes (Quit, an update restarting it), the tray
        # icon goes first: left behind, its thread would keep the app alive
        try:
            if getattr(self, "_tray", None) is not None:
                self._tray.hide()
        except Exception:
            pass
        super().destroy()

    def _hidden(self):
        """Minimised, or away in the tray: not on screen either way."""
        try:
            return self.state() in ("iconic", "withdrawn")
        except Exception:
            return False

    def _native_icon(self, win=None):
        """
        Set the window's icons through Windows directly, at the sizes it
        actually draws them.

        Why the taskbar icon was blurry: Tk reads icon.ico itself and, for
        the modern 32-bit frames it contains, falls back to the FIRST
        frame in the file -- the 16px one -- for both the title-bar and
        the taskbar icon. The taskbar draws at 24px, so it stretched a
        16px image by half again. (The square corners in the taskbar gave
        it away: only the 16/20px frames have them.)

        LoadImage with a size picks the matching frame out of the .ico,
        the same way Windows does for the exe on the desktop. The taskbar
        gets 24px times the display scale, the title bar 16px times it.

        win: another window of the app's (a dialog) to give the same icons;
        the main window if not given.
        """
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes
            u = ctypes.windll.user32
            ico = _asset("icon.ico")
            if not ico.exists():
                return

            # The real display scale. This app isn't DPI-aware, so Windows
            # reports 96 dpi to it whatever the setting; asking from a
            # thread that is temporarily DPI-aware gets the true value.
            dpi = 96
            try:
                u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
                u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
                old = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
                try:
                    dpi = u.GetDpiForSystem() or 96
                finally:
                    if old:
                        u.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
            except Exception:
                pass
            scale = dpi / 96.0

            u.LoadImageW.restype = ctypes.c_void_p
            u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                     wintypes.UINT, ctypes.c_int,
                                     ctypes.c_int, wintypes.UINT]
            u.GetParent.restype = wintypes.HWND
            u.GetParent.argtypes = [wintypes.HWND]
            u.SendMessageW.restype = ctypes.c_void_p
            u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                       wintypes.WPARAM, ctypes.c_void_p]
            IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10

            # loaded once per size and kept, so the handles outlive this
            # call and setting them again doesn't load new ones
            cache = self.__dict__.setdefault("_icons", {})

            def load(px):
                px = int(round(px))
                if not cache.get(px):
                    cache[px] = u.LoadImageW(None, str(ico), IMAGE_ICON, px,
                                             px, LR_LOADFROMFILE)
                return cache[px]

            big = load(24 * scale)       # taskbar
            small = load(16 * scale)     # title bar
            if not big:
                self.log("icon: could not load icon.ico")
                return
            w = win or self
            hwnd = u.GetParent(w.winfo_id()) or w.winfo_id()
            WM_SETICON = 0x80
            u.SendMessageW(hwnd, WM_SETICON, 1, big)
            u.SendMessageW(hwnd, WM_SETICON, 0, small or big)
            # The window class's icons too -- every Tk window shares the
            # class, and it's where Windows looks when a window's own icon
            # is reset -- so Tk's 16px default can't come back.
            try:
                set_cls = getattr(u, "SetClassLongPtrW", None) or u.SetClassLongW
                set_cls.restype = ctypes.c_void_p
                set_cls.argtypes = [wintypes.HWND, ctypes.c_int,
                                    ctypes.c_void_p]
                GCLP_HICON, GCLP_HICONSM = -14, -34
                set_cls(hwnd, GCLP_HICON, big)
                set_cls(hwnd, GCLP_HICONSM, small or big)
            except Exception:
                pass
            if win is None:
                self.log(f"icon: set at {int(round(24 * scale))}px "
                         f"(display {int(scale * 100)}%)")
        except Exception as e:
            self.log(f"icon: {e}")

    def _dialog_icon(self, dlg):
        """The app's icon on a dialog's title bar and, when it has its own
        taskbar button (the update prompt while the app is minimised),
        there too."""
        self.after(50, lambda: dlg.winfo_exists() and self._native_icon(dlg))

    def _style(self):
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", background=SURFACE, foreground=TEXT,
                    fieldbackground=PANEL, bordercolor=LINE,
                    lightcolor=LINE, darkcolor=LINE)
        s.configure("TNotebook", background=SURFACE, borderwidth=0)
        # tabs: quiet words on the paper; the one you're on in ink
        s.configure("TNotebook.Tab", background=SURFACE, foreground=MUTED,
                    padding=(16, 8), borderwidth=0, font=semi(10),
                    bordercolor=SURFACE, lightcolor=SURFACE)
        s.map("TNotebook.Tab",
              background=[("selected", INK), ("active", HOVER)],
              foreground=[("selected", "#ffffff"), ("active", TEXT)],
              bordercolor=[("selected", INK)],
              lightcolor=[("selected", INK)])
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                    foreground=TEXT, rowheight=28, borderwidth=0,
                    relief="flat")
        s.configure("Treeview.Heading", background=SURFACE, foreground=MUTED,
                    borderwidth=0, relief="flat", font=semi(9))
        s.map("Treeview.Heading", background=[("active", HOVER)])
        # a selected row is highlighted, like the site's yellow marker
        s.map("Treeview", background=[("selected", SELECT)],
              foreground=[("selected", TEXT)])
        # plain buttons: white with a thin edge
        s.configure("TButton", background=PANEL, foreground=TEXT,
                    bordercolor=LINE, lightcolor=PANEL, darkcolor=PANEL,
                    borderwidth=1, padding=(14, 7), focuscolor=PANEL)
        s.map("TButton", background=[("active", HOVER)],
              lightcolor=[("active", HOVER)], darkcolor=[("active", HOVER)])
        # the main action on a screen: ink, white text
        s.configure("Go.TButton", background=INK, foreground="#ffffff",
                    bordercolor=INK, lightcolor=INK, darkcolor=INK,
                    focuscolor=INK)
        s.map("Go.TButton", background=[("active", INK_HI)],
              bordercolor=[("active", INK_HI)],
              lightcolor=[("active", INK_HI)], darkcolor=[("active", INK_HI)])
        # yellow, kept for Sign in and updates -- dark text on it
        s.configure("Gold.TButton", background=ACCENT, foreground=TEXT,
                    bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT,
                    focuscolor=ACCENT)
        s.map("Gold.TButton", background=[("active", ACCENT_DK)],
              bordercolor=[("active", ACCENT_DK)],
              lightcolor=[("active", ACCENT_DK)],
              darkcolor=[("active", ACCENT_DK)])
        s.configure("TCombobox", fieldbackground=PANEL,
                    background=PANEL, foreground=TEXT, arrowcolor=TEXT,
                    bordercolor=LINE, borderwidth=1, padding=(8, 6))
        # the deck picker drives the whole dashboard, so it gets a size
        # that reads at a glance rather than the default control text
        s.configure("Big.TCombobox", fieldbackground=PANEL,
                    background=PANEL, foreground=TEXT, arrowcolor=TEXT,
                    bordercolor=LINE, borderwidth=1, padding=(10, 8))
        s.configure("TCheckbutton", background=SURFACE, foreground=TEXT)
        # the pickers are read-only, which clam draws grey; keep them white
        for st in ("TCombobox", "Big.TCombobox"):
            s.map(st, fieldbackground=[("readonly", PANEL)],
                  background=[("active", HOVER), ("readonly", PANEL)],
                  selectbackground=[("readonly", PANEL)],
                  selectforeground=[("readonly", TEXT)])
        self.option_add("*TCombobox*Listbox.font", ui(12))
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", SELECT)
        self.option_add("*TCombobox*Listbox.selectForeground", TEXT)

    def _build(self):
        # the navy bar, full width, as on the site
        bar = tk.Frame(self, bg=HEADER)
        bar.pack(fill="x")
        inner_bar = tk.Frame(bar, bg=HEADER)
        inner_bar.pack(fill="x", padx=16, pady=10)
        bar = inner_bar

        logo = _asset("logo_small.png")
        if logo.exists():
            try:
                self.logo_img = tk.PhotoImage(file=str(logo))
                tk.Label(bar, image=self.logo_img, bg=HEADER,
                         fg=HEADER_FG).pack(side="left")
            except Exception:
                pass

        title = tk.Frame(bar, bg=HEADER)
        title.pack(side="left", padx=10)
        tk.Label(title, text=APP_NAME, bg=HEADER, fg=HEADER_FG,
                 font=semi(16)).pack(anchor="w")
        self.status = tk.Label(title, text="\u25cf not tracking", bg=HEADER,
                               fg="#a9b6da", font=ui(9))
        self.status.pack(anchor="w")

        # Right side of the header: account state, and the tracking
        # controls only when they are actually useful. Tracking starts and
        # stops with the game, so a Stop button is clutter; it stays in
        # developer mode for when something needs poking.
        self.btn_refresh = ttk.Button(bar, text="Refresh",
                                      command=self.refresh)
        self.btn = ttk.Button(bar, text="Start tracking", style="Go.TButton",
                              command=self.toggle)

        self.acct = tk.Frame(bar, bg=HEADER)
        self.acct.pack(side="right")
        self.acct_label = tk.Label(self.acct, text="", bg=HEADER,
                                   fg="#a9b6da", font=ui(10))
        self.btn_account = ttk.Button(self.acct, text="Sign in",
                                      style="Gold.TButton",
                                      command=self._cloud_browser_login)
        self.btn_cloud_sync = ttk.Button(self.acct, text="Sync",
                                         command=self._cloud_sync)
        # Shown only when a newer build is out; stays until updated, so
        # closing the popup with "Later" doesn't lose the way back to it.
        self.btn_update = ttk.Button(self.acct, text="Update available",
                                     style="Gold.TButton",
                                     command=lambda: self._show_update(
                                         force=True))

        # Not signed in: a strip under the header saying the games so far
        # are only on this computer, with the way to an account. Shown and
        # filled in by _nudge_state.
        self.nudge = tk.Frame(self, bg="#fff6d6",
                              highlightbackground="#efd98a",
                              highlightthickness=1)
        # a Text rather than a Label, so the game count can be bold blue
        # while the sentence still wraps in a narrow window
        self.nudge_text = tk.Text(self.nudge, bg="#fff6d6", fg=TEXT,
                                  font=ui(10), wrap="word", height=1,
                                  bd=0, highlightthickness=0, cursor="arrow",
                                  takefocus=0)
        self.nudge_text.tag_configure("n", foreground=WIN,
                                      font=ui(10, "bold"))
        ttk.Button(self.nudge, text="Create a free account",
                   style="Gold.TButton",
                   command=lambda: self._cloud_browser_login(new=True)
                   ).pack(side="right", padx=(0, 12), pady=6)
        # packed after the buttons, so it's the text that wraps when the
        # window is narrow, never the buttons that get cut
        self.nudge_text.pack(side="left", fill="x", expand=True,
                             padx=(12, 10), pady=8)
        self.nudge_text.bind("<Configure>", lambda e: self._nudge_fit())

        nb = ttk.Notebook(self)
        self.nb = nb
        nb.pack(fill="both", expand=True, padx=16, pady=(10, 16))
        self.tab_dash = tk.Frame(nb, bg=SURFACE)
        self.tab_matches = tk.Frame(nb, bg=SURFACE)
        self.tab_act = tk.Frame(nb, bg=SURFACE)
        self.tab_set = tk.Frame(nb, bg=SURFACE)
        self.tab_about = tk.Frame(nb, bg=SURFACE)
        for t, n in ((self.tab_dash, "My stats"), (self.tab_matches, "Matches"),
                     (self.tab_act, "Activity"),
                     (self.tab_set, "Settings"), (self.tab_about, "About")):
            nb.add(t, text=n)

        self._build_dash()
        self._build_matches()
        self._build_activity()
        self._build_settings()
        self._build_about()
        self._apply_dev_mode()
        self._header_state()

    # ---- dashboard
    def _build_dash(self):
        head = tk.Frame(self.tab_dash, bg=SURFACE)
        head.pack(fill="x", pady=(14, 4))
        tk.Label(head, text="Deck", bg=SURFACE, fg=MUTED,
                 font=ui(11)).pack(side="left", padx=(6, 8))
        self.deck_filter = ttk.Combobox(head, state="readonly", width=30,
                                        style="Big.TCombobox",
                                        font=ui(13),
                                        values=["All decks"])
        self.deck_filter.set("All decks")
        self.deck_filter.pack(side="left")
        self.deck_filter.bind("<<ComboboxSelected>>",
                              lambda e: self.refresh(keep=True))

        self.filter_note = tk.Label(head, text="", bg=SURFACE, fg=MUTED,
                                    font=ui(9))
        self.filter_note.pack(side="left", padx=12)

        self.cards = tk.Frame(self.tab_dash, bg=SURFACE)
        self.cards.pack(fill="x", pady=(10, 8))
        self.card_widgets = {}
        for i, (key, label) in enumerate([
                ("record", "Record"), ("wr", "Win rate"),
                ("first", "Going first"), ("second", "Going second")]):
            f = tk.Frame(self.cards, bg=PANEL, highlightbackground=LINE,
                         highlightthickness=1)
            f.grid(row=0, column=i, padx=6, sticky="nsew", ipady=14)
            self.cards.grid_columnconfigure(i, weight=1)
            tk.Label(f, text=label, bg=PANEL, fg=MUTED,
                     font=ui(10)).pack(anchor="w", padx=16)
            v = tk.Label(f, text="--", bg=PANEL, fg=TEXT,
                         font=num(22))
            v.pack(anchor="w", padx=16)
            sub = tk.Label(f, text="", bg=PANEL, fg=MUTED, font=ui(9))
            sub.pack(anchor="w", padx=16)
            self.card_widgets[key] = (v, sub)

        mid = tk.Frame(self.tab_dash, bg=SURFACE)
        mid.pack(fill="both", expand=True, pady=6)

        tk.Label(mid, text="Recent wins/losses", bg=SURFACE, fg=TEXT,
                 font=semi(12)).pack(anchor="w", padx=6)
        self.form = tk.Frame(mid, bg=SURFACE)
        self.form.pack(anchor="w", padx=6, pady=(4, 14))

        grid = tk.Frame(mid, bg=SURFACE)
        grid.pack(fill="x", padx=6)
        self.stat_rows = {}
        for i, (key, label) in enumerate([
                ("turns", "Median game length"),
                ("pd", "Average prize differential"),
                ("mymull", "Your mulligans (avg)"),
                ("oppmull", "Opponent mulligans (avg)"),
                ("mymdraw", "Cards you drew off their mulligans"),
                ("oppmdraw", "Cards they drew off your mulligans")]):
            r = tk.Frame(grid, bg=SURFACE)
            r.grid(row=i % 3, column=i // 3, sticky="w", padx=(0, 52), pady=5)
            tk.Label(r, text=label, bg=SURFACE, fg=MUTED, width=36,
                     anchor="w", font=ui(10)).pack(side="left")
            v = tk.Label(r, text="--", bg=SURFACE, fg=TEXT,
                         font=num(11))
            v.pack(side="left")
            self.stat_rows[key] = v

        # --- matchups for whichever deck is selected above
        head2 = tk.Frame(mid, bg=SURFACE)
        head2.pack(fill="x", padx=6, pady=(18, 4))
        self.mu_title = tk.Label(head2, text="Matchups", bg=SURFACE, fg=TEXT,
                                 font=semi(12))
        self.mu_title.pack(side="left")

        self.mu_tree = ttk.Treeview(
            mid, columns=("name", "rec", "wr", "n"), show="headings",
            height=9)
        for c, h, w, anchor in (("name", "Opponent deck", 300, "w"),
                                ("rec", "W-L", 90, "w"),
                                ("wr", "Win rate", 100, "w"),
                                ("n", "Games", 70, "w")):
            self.mu_tree.heading(c, text=h)
            self.mu_tree.column(c, width=w, anchor=anchor)
        self.mu_tree.tag_configure("good", foreground=WIN)
        self.mu_tree.tag_configure("bad", foreground=RED)
        self.mu_tree.pack(fill="both", expand=True, padx=6, pady=(0, 6))

    # ---- matches
    def _build_matches(self):
        pane = tk.PanedWindow(self.tab_matches, orient="horizontal", bg=SURFACE,
                              sashwidth=6, borderwidth=0)
        pane.pack(fill="both", expand=True, pady=10)

        left = tk.Frame(pane, bg=SURFACE)
        cols = ("when", "result", "mydeck", "opp", "arch", "order", "turns",
                "prizes", "mull")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", height=20)
        for c, t, w in [("when", "When", 108), ("result", "Result", 60),
                        ("mydeck", "Your deck", 136), ("opp", "Opponent", 108),
                        ("arch", "Their deck", 136), ("order", "Order", 60),
                        ("turns", "Turns", 52), ("prizes", "Prizes", 58),
                        ("mull", "Mull", 52)]:
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w")
        self.tree.tag_configure("win", foreground=WIN)
        self.tree.tag_configure("loss", foreground=LOSS)
        self.tree.tag_configure("ignored", foreground=MUTED)
        self.tree.bind("<<TreeviewSelect>>", self._show_detail)
        self.tree.bind("<Double-1>", lambda e: self._view_log())

        # the buttons and the note under them are packed from the bottom
        # first, so a short window shrinks the list rather than hiding them
        self._toast_lbl = tk.Label(left, text="", bg=SURFACE, fg=MUTED,
                                   font=ui(9), anchor="w")
        self._toast_lbl.pack(side="bottom", fill="x", pady=(4, 0))
        btns = tk.Frame(left, bg=SURFACE)
        btns.pack(side="bottom", fill="x", pady=(6, 0))
        self.tree.pack(fill="both", expand=True)
        ttk.Button(btns, text="Watch replay", style="Go.TButton",
                   command=self._watch_replay).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="View battle log",
                   command=self._view_log).pack(side="left", padx=(0, 8))
        tk.Label(btns, text="or double-click a match for its log",
                 bg=SURFACE, fg=MUTED, font=ui(9)).pack(side="left")
        pane.add(left, stretch="always")

        right = tk.Frame(pane, bg=SURFACE, width=380)
        tk.Label(right, text="Cards seen", bg=SURFACE, fg=TEXT,
                 font=semi(12)).pack(anchor="w", padx=10,
                                                    pady=(0, 4))
        self.detail = tk.Text(right, bg=PANEL, fg=TEXT, relief="flat",
                              font=("Consolas", 9), wrap="word", width=44,
                              insertbackground=TEXT)
        self.detail.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        self.detail.tag_configure("hdr", foreground=TEXT,
                                  font=("Consolas", 9, "bold"))
        self.detail.configure(state="disabled")

        pane.add(right)

    # ---- activity
    def _build_activity(self):
        self.act = tk.Text(self.tab_act, bg=CONSOLE, fg=CONSOLE_FG,
                           relief="flat", font=("Consolas", 9), wrap="word")
        self.act.pack(fill="both", expand=True, pady=10)
        self.act.insert("end",
                        "Press 'Start tracking', then play a match.\n"
                        "Both decks are detected from the battle log "
                        "automatically.\n")
        self.act.configure(state="disabled")

    def _touchpad(self, e):
        """
        Two-finger trackpad scrolling. Tk 9 delivers it as its own event,
        which some widgets handle by themselves and others (the canvas
        Settings and About scroll on) ignore. Whatever is under the
        pointer and can scroll, and doesn't already, is scrolled by the
        distance the fingers moved.
        """
        try:
            dx, dy = (float(v) for v in self.tk.splitlist(
                self.tk.call("tk::PreciseScrollDeltas", e.delta)))
        except (tk.TclError, ValueError):
            return
        if not dy:
            return
        try:
            w = self.winfo_containing(*self.winfo_pointerxy())
        except (tk.TclError, KeyError):
            return
        while w is not None:
            if hasattr(w, "yview") and callable(w.yview):
                break
            w = w.master
        if w is None:
            return
        try:
            for tag in w.bindtags():
                if tag != "all" and "<TouchpadScroll>" in w.bind_class(tag):
                    return               # it scrolls itself
            first, last = (float(v) for v in w.yview())
            if first <= 0 and last >= 1:
                return                   # it all fits: nothing to scroll
            total = w.winfo_height() / max(last - first, 1e-6)
            w.yview_moveto(max(0.0, first - dy / total))
        except (tk.TclError, ValueError, TypeError):
            pass

    def _scrollable(self, parent):
        """
        A frame that scrolls when its contents outgrow the window.

        Settings is taller than a windowed app, so without this the
        bottom of the tab is simply unreachable. The scrollbar only
        appears when it is needed, and the wheel is bound on enter and
        unbound on leave so it does not hijack scrolling elsewhere.
        """
        outer = tk.Frame(parent, bg=SURFACE)
        outer.pack(fill="both", expand=True)

        canvas = tk.Canvas(outer, bg=SURFACE, highlightthickness=0)
        bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=SURFACE)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)

        def on_inner(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            need = inner.winfo_reqheight() > canvas.winfo_height()
            if need and not bar.winfo_ismapped():
                bar.pack(side="right", fill="y")
            elif not need and bar.winfo_ismapped():
                bar.pack_forget()

        def on_canvas(e):
            # keep the content the full width of the viewport, so text
            # wrapping and right-aligned widgets behave
            canvas.itemconfigure(window, width=e.width)
            on_inner()

        inner.bind("<Configure>", on_inner)
        canvas.bind("<Configure>", on_canvas)

        def wheel(e):
            if inner.winfo_reqheight() <= canvas.winfo_height():
                return
            # Windows and macOS report delta differently; Linux sends
            # Button-4/5 instead
            step = -1 if getattr(e, "num", None) == 4 else (
                1 if getattr(e, "num", None) == 5 else
                int(-e.delta / (120 if abs(e.delta) >= 120 else 1)))
            canvas.yview_scroll(step, "units")

        def bind_wheel(_e=None):
            canvas.bind_all("<MouseWheel>", wheel)
            canvas.bind_all("<Button-4>", wheel)
            canvas.bind_all("<Button-5>", wheel)

        def unbind_wheel(_e=None):
            canvas.unbind_all("<MouseWheel>")
            canvas.unbind_all("<Button-4>")
            canvas.unbind_all("<Button-5>")

        outer.bind("<Enter>", bind_wheel)
        outer.bind("<Leave>", unbind_wheel)
        return inner

    # ---- settings
    def _build_settings(self):
        wrap = self._scrollable(self.tab_set)
        wrap.configure(padx=8, pady=16)

        self.set_vars = {}
        opts = [
            ("start_with_windows", "Start Full Bench when you log in",
             "Adds Full Bench to your login items. You can also turn it "
             "off in System Settings, under General > Login Items.")
            if MAC else
            ("start_with_windows", "Start Full Bench when Windows starts",
             "Adds a per-user entry under Run in the registry. No admin "
             "rights needed, and you can also turn it off from Task "
             "Manager's Startup tab."),
            ("auto_track_on_game_launch",
             "Start tracking automatically when PTCGL launches",
             "Detects the game window or process and begins watching, so "
             "you never have to remember to press Start."),
            ("stop_tracking_on_game_exit",
             "Stop tracking when PTCGL closes",
             "Releases the screen watcher when you're done playing."),
            ("start_minimised", "Start minimised",
             "Useful together with the option above."),
        ] + ([] if MAC else [
            ("minimise_to_tray", "Minimise to the tray",
             "Minimising the window, or closing it with the X, hides it "
             "by the clock instead and Full Bench keeps recording your "
             "matches. Click the icon there to open it again, or "
             "right-click it and choose Quit to close it. With Start "
             "minimised it starts there too."),
        ]) + [
            ("block_continue",
             "Block the Continue button while the log is being saved",
             "Puts a small cover over the Continue button while the log "
             "is copied, so a stray click can't throw the match away. If "
             "the copy misses, it tries again, then asks you to click "
             "Battle Log and the copy icon yourself. The cover stays for "
             "up to 20 seconds while you do; Skip on the pop-up removes "
             "it straight away."),
            ("match_toast",
             "Show a pop-up when a match is recorded",
             "A small notice in the corner of the game window with the "
             "result and whether it synced to fullbench.gg. It never "
             "takes focus from the game and disappears after a few "
             "seconds, or click it to close it."),
            ("hide_email",
             "Hide my email address",
             "Shows \"signed in\" instead of your email at the top of the "
             "app and in Settings. Useful when streaming or sharing "
             "screenshots."),
            ("ignore_no_attack",
             "Ignore matches where neither player attacked",
             "An instant concede is not a game, and counting it moves "
             "your win rate without saying anything about how the decks "
             "play. These matches are still recorded and still visible "
             "in the Matches tab, they just don't count."),
            ("developer_mode", "Developer mode",
             "Shows the Activity tab: a live log of what the watchers are "
             "doing. Useful when something isn't being captured, noise "
             "otherwise. Problems are reported next to the app title "
             "whether this is on or not."),
        ]
        for key, label, blurb in opts:
            row = tk.Frame(wrap, bg=SURFACE)
            row.pack(fill="x", pady=(6, 2), anchor="w")
            v = tk.BooleanVar(value=bool(self.cfg.get(key)))
            self.set_vars[key] = v
            tk.Checkbutton(
                row, text=label, variable=v,
                command=lambda k=key: self._on_setting(k),
                bg=SURFACE, fg=TEXT, selectcolor=PANEL,
                activebackground=SURFACE, activeforeground=TEXT,
                borderwidth=0, highlightthickness=0,
                font=ui(10)).pack(anchor="w")
            tk.Label(wrap, text=blurb, bg=SURFACE, fg=MUTED,
                     font=ui(9), wraplength=680,
                     justify="left").pack(anchor="w", padx=26, pady=(0, 8))

        self.set_note = tk.Label(wrap, text="", bg=SURFACE, fg=MUTED,
                                 font=ui(9))
        self.set_note.pack(anchor="w", pady=(10, 0))

        # --- cloud sync
        tk.Label(wrap, text="Cloud sync", bg=SURFACE, fg=TEXT,
                 font=semi(12)).pack(anchor="w", pady=(22, 4))
        tk.Label(wrap,
                 text="Optional. Sign in and your history is kept in your "
                      "account, so two PCs share one record and nothing is "
                      "lost if this machine dies. Your matches also count "
                      "towards the deck statistics on fullbench.gg \u2014 "
                      "counts by deck only, never player names, yours or "
                      "your opponents'.",
                 bg=SURFACE, fg=MUTED, font=ui(9), wraplength=700,
                 justify="left").pack(anchor="w", pady=(0, 10))

        self.cloud_btns = tk.Frame(wrap, bg=SURFACE)
        self.cloud_btns.pack(anchor="w")

        # One button. Signing in happens in the browser, where the
        # address bar and the certificate are visible -- which is the
        # whole point, and is undone by also offering to take a password
        # here.
        self.btn_browser = ttk.Button(self.cloud_btns,
                                      text="Sign in at fullbench.gg",
                                      style="Go.TButton",
                                      command=self._cloud_browser_login)
        self.btn_sync = ttk.Button(self.cloud_btns, text="Sync now",
                                   style="Go.TButton",
                                   command=self._cloud_sync)
        self.btn_signout = ttk.Button(self.cloud_btns, text="Sign out",
                                      command=self._cloud_signout)

        v = tk.BooleanVar(value=bool(self.cfg.get("cloud_auto_sync", True)))
        self.set_vars["cloud_auto_sync"] = v
        self.chk_auto = tk.Checkbutton(
            wrap, text="Sync automatically after each match", variable=v,
            command=lambda: self._on_setting("cloud_auto_sync"),
            bg=SURFACE, fg=TEXT, selectcolor=PANEL, activebackground=SURFACE,
            activeforeground=TEXT, borderwidth=0, highlightthickness=0,
            font=ui(10))
        self.chk_auto.pack(anchor="w", pady=(10, 0))

        self.cloud_note = tk.Label(wrap, text="", bg=SURFACE, fg=MUTED,
                                   font=ui(9), wraplength=700,
                                   justify="left")
        self.cloud_note.pack(anchor="w", pady=(8, 0))
        self._cloud_state()
        if self.cfg.get("cloud_token"):
            self.cloud_note.configure(text=self._signed_in_text(), fg=MUTED)

        tk.Label(wrap, text="Game", bg=SURFACE, fg=TEXT,
                 font=semi(12)).pack(anchor="w", pady=(18, 4))
        self.game_lbl = tk.Label(wrap, text="checking...", bg=SURFACE,
                                 fg=MUTED, font=ui(10))
        self.game_lbl.pack(anchor="w")

        # keep the checkbox honest if the registry says otherwise
        try:
            actual = self.settings_mod.startup_enabled()
            self.set_vars["start_with_windows"].set(actual)
            self.cfg["start_with_windows"] = actual
        except Exception:
            pass

    def _on_setting(self, key):
        val = self.set_vars[key].get()
        self.cfg[key] = val
        self.settings_mod.save(self.cfg)

        if key == "start_with_windows":
            ok, msg = self.settings_mod.set_startup(val)
            self.set_note.configure(text=msg, fg=TEXT if ok else RED)
            if not ok:
                self.set_vars[key].set(not val)
                self.cfg[key] = not val
                self.settings_mod.save(self.cfg)
        elif key == "minimise_to_tray":
            if self._tray_apply():
                self.set_note.configure(
                    text="saved. Minimising or closing the window now "
                         "hides it by the clock" if val else "saved",
                    fg=MUTED)
            else:
                self.set_vars[key].set(False)
                self.cfg[key] = False
                self.settings_mod.save(self.cfg)
                self._tray_apply()
                self.set_note.configure(
                    text="The tray icon couldn't be shown on this "
                         "computer, so this stays off.", fg=RED)
        elif key == "developer_mode":
            self._apply_dev_mode()
            self._header_state()
            self.set_note.configure(
                text="Activity tab shown" if val else "Activity tab hidden",
                fg=MUTED)
        elif key == "hide_email":
            self._header_state()
            if self.cfg.get("cloud_token"):
                self.cloud_note.configure(text=self._signed_in_text(),
                                          fg=MUTED)
            self.set_note.configure(text="saved", fg=MUTED)
        else:
            self.set_note.configure(text="saved", fg=MUTED)

    def _signed_in_text(self):
        """'signed in as you@x.com', or just 'signed in' when hidden."""
        email = self.cfg.get("cloud_email", "")
        if self.cfg.get("hide_email") or not email:
            return "signed in"
        return f"signed in as {email}"

    def _hide_email_in(self, msg):
        """Take the address out of a message from the server."""
        email = self.cfg.get("cloud_email", "")
        if self.cfg.get("hide_email") and email and email in msg:
            msg = msg.replace(f" as {email}", "").replace(email, "")
        return msg

    def _build_about(self):
        wrap = self._scrollable(self.tab_about)
        wrap.configure(padx=8, pady=14)

        head = tk.Frame(wrap, bg=SURFACE)
        head.pack(fill="x")
        tk.Label(head, text=APP_NAME, bg=SURFACE, fg=TEXT,
                 font=semi(15)).pack(side="left")
        tk.Label(head, text=f"version {VERSION}", bg=SURFACE, fg=HEADER,
                 font=ui(10)).pack(side="left", padx=10)

        tk.Label(wrap, text="Stat tracker for Pokemon TCG Live, built from "
                            "the post-match battle log.",
                 bg=SURFACE, fg=MUTED, font=ui(10),
                 wraplength=760, justify="left").pack(anchor="w", pady=(4, 2))
        # how the automatic copy has been going (cloud.capture_totals)
        self.capture_lbl = tk.Label(wrap, text="", bg=SURFACE, fg=MUTED,
                                    font=ui(10), wraplength=760, justify="left")
        self.capture_lbl.pack(anchor="w", pady=(0, 8))
        self._capture_line()

        if DONATE_URL:
            sup = tk.Frame(wrap, bg=PANEL, highlightbackground=LINE,
                           highlightthickness=1)
            sup.pack(anchor="w", fill="x", pady=(0, 12))
            tk.Label(sup, text="Full Bench is free and will stay free. If "
                               "it's useful, a small tip covers the server.",
                     bg=PANEL, fg=TEXT, font=ui(10),
                     wraplength=560, justify="left").pack(side="left",
                                                         padx=14, pady=10)
            ttk.Button(sup, text=DONATE_LABEL, style="Go.TButton",
                       command=lambda: __import__("webbrowser").open(
                           DONATE_URL)).pack(side="right", padx=14, pady=8)

        if DISCORD_URL:
            dc = tk.Frame(wrap, bg=PANEL, highlightbackground=LINE,
                          highlightthickness=1)
            dc.pack(anchor="w", fill="x", pady=(0, 12))
            tk.Label(dc, text="Found a bug, or have an idea for Full Bench? "
                              "Tell us on Discord.",
                     bg=PANEL, fg=TEXT, font=ui(10),
                     wraplength=560, justify="left").pack(side="left",
                                                         padx=14, pady=10)
            ttk.Button(dc, text="Report a bug or leave a suggestion",
                       command=lambda: __import__("webbrowser").open(
                           DISCORD_URL)).pack(side="right", padx=14, pady=8)

        tk.Label(wrap, text="Changelog", bg=SURFACE, fg=TEXT,
                 font=semi(12)).pack(anchor="w")

        inner = tk.Frame(wrap, bg=SURFACE)
        inner.pack(fill="both", expand=True, pady=(6, 0))

        # the last five releases; the full history stays in version.py
        # and on GitHub
        for ver, date, notes in CHANGELOG[:5]:
            row = tk.Frame(inner, bg=SURFACE)
            row.pack(fill="x", anchor="w", pady=(10, 2))
            tk.Label(row, text=ver, bg=SURFACE, fg=HEADER,
                     font=semi(11)).pack(side="left")
            tk.Label(row, text=date, bg=SURFACE, fg=MUTED,
                     font=ui(9)).pack(side="left", padx=8)
            for n in notes:
                tk.Label(inner, text="\u2022  " + n, bg=SURFACE, fg=MUTED,
                         font=ui(9), wraplength=740,
                         justify="left").pack(anchor="w", padx=10, pady=1)
        if len(CHANGELOG) > 5:
            older = tk.Label(inner, text="Older versions: see the releases "
                             "on GitHub", bg=SURFACE, fg=HEADER,
                             font=ui(9, "underline"),
                             cursor="hand2")
            older.pack(anchor="w", pady=(10, 0))
            older.bind("<Button-1>", lambda e: __import__("webbrowser").open(
                "https://github.com/heatfireash/FullBench/releases"))

        tk.Label(wrap, text="Not produced by, endorsed by, or affiliated "
                            "with Pokemon, Nintendo, Game Freak or Creatures.",
                 bg=SURFACE, fg=MUTED, font=ui(8),
                 wraplength=760, justify="left").pack(anchor="w", pady=(12, 0))

    def _set_status_line(self):
        if self.stop_evt:
            self.status.configure(text="\u25cf tracking", fg="#8fe3a8")
        else:
            self.status.configure(text="\u25cf not tracking", fg="#a9b6da")

    def _header_state(self):
        """
        Show only what is worth showing.

        Signed in -> the account and a Sync button. Not signed in -> a
        Sign in button. Tracking controls appear when tracking is off (so
        it can be started by hand) or whenever developer mode is on.
        """
        dev = bool(self.cfg.get("developer_mode"))
        email = self.cfg.get("cloud_email") if self.cfg.get("cloud_token") else None

        for w in (self.acct_label, self.btn_account, self.btn_cloud_sync,
                  self.btn_update):
            w.pack_forget()
        info = getattr(self, "_update_info", None)
        if info:
            self.btn_update.configure(
                text="Update to sync" if info.get("must")
                else "Update available")
            self.btn_update.pack(side="left", padx=(0, 10))
        if email:
            self.acct_label.configure(text=self._signed_in_text())
            self.acct_label.pack(side="left", padx=(0, 10))
            self.btn_cloud_sync.pack(side="left")
        else:
            self.btn_account.pack(side="left")
        self._nudge_state()

        self.btn.pack_forget()
        self.btn_refresh.pack_forget()
        if dev:
            self.btn_refresh.pack(side="right", padx=(8, 10))
            self.btn.pack(side="right")
        elif not self.stop_evt:
            self.btn.pack(side="right", padx=(0, 10))

    def _local_games(self):
        """Games this computer has saved (ignored ones aside)."""
        try:
            rows = q("SELECT COUNT(*) AS n FROM matches WHERE "
                     "COALESCE(excluded,'') = ''")
            return rows[0]["n"] if rows else 0
        except Exception:
            return 0

    def _nudge_state(self):
        """The strip under the header: only while nobody is signed in,
        saying how many games are on this computer and nowhere else."""
        nudge = getattr(self, "nudge", None)
        if nudge is None:
            return
        if self.cfg.get("cloud_token"):
            nudge.pack_forget()
            return
        n = self._local_games()
        if n:
            parts = [("Your ", ""),
                     (f"{n} game{'s' if n != 1 else ''}", "n"),
                     (f" {'are' if n != 1 else 'is'} saved only on this "
                      f"{DEVICE}. Make a free account to keep "
                      f"{'them' if n != 1 else 'it'}, watch replays and see "
                      "your stats on any computer or your phone.", "")]
        else:
            parts = [("Make a free account and every game you play is saved "
                      "to it: replays, stats and your history on any computer "
                      "or your phone.", "")]
        t = self.nudge_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        for text, tag in parts:
            t.insert("end", text, tag)
        t.configure(state="disabled")
        if not nudge.winfo_ismapped():
            nudge.pack(fill="x", padx=16, pady=(10, 0), before=self.nb)
        self._nudge_fit()

    def _nudge_fit(self):
        """As many lines as the strip's sentence wraps to."""
        t = self.nudge_text
        try:
            t.update_idletasks()
            lines = t.count("1.0", "end", "displaylines")
            lines = lines[0] if isinstance(lines, tuple) else lines
            if lines and int(t.cget("height")) != lines:
                t.configure(height=lines)
        except tk.TclError:
            pass

    def _apply_dev_mode(self):
        """
        Show or hide the Activity tab.

        The tab is only detached from the notebook -- the widget and its
        text buffer stay alive, so turning developer mode back on shows
        the full history rather than starting blank.
        """
        on = bool(self.cfg.get("developer_mode"))
        try:
            # setting the tab's state keeps it in place; notebook.hide()
            # followed by insert() does not clear the hidden state, so the
            # tab would never come back.
            self.nb.tab(self.tab_act, state="normal" if on else "hidden")
        except tk.TclError:
            pass

    # ---- cloud sync
    def _server(self):
        import cloud
        return cloud.DEFAULT_SERVER

    def _cloud_state(self):
        """Show either the sign-in button or the signed-in controls."""
        signed_in = bool(self.cfg.get("cloud_token"))
        for b in (self.btn_browser, self.btn_sync, self.btn_signout):
            b.pack_forget()
        if signed_in:
            self.btn_sync.pack(side="left")
            self.btn_signout.pack(side="left", padx=8)
        else:
            self.btn_browser.pack(side="left")

    def _cloud_browser_login(self, new=False):
        """
        Sign in through the browser.

        The app never sees a password. It asks the server for a short
        code, opens the site, and waits for you to approve this computer
        there -- where you can see the address bar and the certificate.
        """
        import cloud
        import webbrowser
        url = self._server()
        if getattr(self, "_login_busy", False):
            # already waiting for an approval: open that page again, in
            # case the browser window was closed
            try:
                if getattr(self, "_login_url", None):
                    webbrowser.open(self._login_url)
            except Exception:
                pass
            return
        self._login_busy = True
        self._login_url = None
        self._login_note("opening your browser\u2026", MUTED)

        def run():
            try:
                self._browser_login(cloud, url, new)
            finally:
                self._login_busy = False

        threading.Thread(target=run, daemon=True).start()

    def _login_note(self, text, fg=MUTED):
        """The sign-in's progress line: in Settings, and on the welcome
        if that is showing."""
        self.cloud_note.configure(text=text, fg=fg)
        gate = getattr(self, "_gate", None)
        if gate is not None and gate.is_open:
            gate.set_status(text, fg)

    def _browser_login(self, cloud, url, new=False):
        """The worker half of _cloud_browser_login (runs off the main
        thread). new: open the browser on the sign-up form."""
        ok, info, msg = cloud.start_browser_login(url)
        if not ok:
            self.after(0, lambda: self._login_note(msg, RED))
            return
        import webbrowser
        page = info["verify_url"] + ("&new=1" if new else "")
        self._login_url = page
        try:
            webbrowser.open(page)
        except Exception:
            pass
        if new:
            note = ("Finish in your browser: sign up with Google or Discord, "
                    "or with your email (then open the email we send and "
                    "press Confirm). Then press Connect it, and Full Bench "
                    f"signs in by itself. Code: {info['user_code']}")
        else:
            note = (f"approve this computer in your browser. "
                    f"Code: {info['user_code']}")
        self.after(0, lambda: self._login_note(note, MUTED))

        started = time.time()
        deadline = started + info.get("expires_in", 600)
        interval = max(1, int(info.get("interval", 2)))
        while time.time() < deadline:
            # often at first, when it's most likely to be approved soon;
            # less often while someone's off finding an email
            time.sleep(interval if time.time() - started < 300 else 5)
            state, token, m = cloud.poll_browser_login(
                url, info["device_code"])
            if state == "approved":
                def done():
                    self.cfg["cloud_token"] = token
                    self.cfg["cloud_email"] = m.replace(
                        "signed in as ", "").strip()
                    self.settings_mod.save(self.cfg)
                    self._cloud_state()
                    self._header_state()
                    self.cloud_note.configure(
                        text=self._signed_in_text(), fg=WIN)
                    self._gate_close()
                    self._cloud_sync(quiet=True)
                self.after(0, done)
                return
            if state == "failed":
                self.after(0, lambda mm=m: self._login_note(mm, RED))
                return
        self.after(0, lambda: self._login_note(
            "That took too long, so the code ran out. Press the button "
            "again; if you made your account, choose sign in.", RED))

    # ---- the sign-in welcome
    def _maybe_gate(self):
        """Show the welcome while nobody is signed in. Waits for the window
        to be on screen (it may start hidden or minimised), and only comes
        up once per start: "continue without signing in" ends it."""
        try:
            if self.cfg.get("cloud_token") or self._gate_done:
                return
            if self._gate is not None and self._gate.is_open:
                return
            if not self.winfo_viewable() or self.state() == "iconic":
                self.after(1500, self._maybe_gate)
                return
            from welcome import SignInGate
            self._gate = SignInGate(self, _asset,
                                    on_signin=self._cloud_browser_login,
                                    on_skip=self._gate_skip,
                                    games=self._local_games())
            self._gate.show()
            self.after(800, self._gate_watch)
        except Exception:
            self._gate = None            # no welcome; the app is unaffected

    def _gate_skip(self):
        self._gate_done = True
        self._gate_close()

    def _gate_close(self):
        gate = getattr(self, "_gate", None)
        if gate is not None:
            gate.close()

    def _gate_watch(self):
        """Take the welcome down if a sign-in finished some other way."""
        gate = getattr(self, "_gate", None)
        if gate is None or not gate.is_open:
            return
        if self.cfg.get("cloud_token"):
            gate.close()
            return
        self.after(800, self._gate_watch)

    def _cloud_signout(self):
        import cloud
        url, token = self._server(), self.cfg.get("cloud_token")

        def run():
            cloud.sign_out(url, token)
        threading.Thread(target=run, daemon=True).start()

        self.cfg["cloud_token"] = ""
        self.cfg["cloud_email"] = ""
        self.settings_mod.save(self.cfg)
        # Signed out, the app goes back to naming decks itself, from your
        # own games -- all of them, so old and new games stay consistent.
        try:
            execute("UPDATE matches SET server_named=0 "
                    "WHERE COALESCE(server_named,0)=1")
        except Exception:
            pass
        self._cloud_state()
        self._header_state()
        self.cloud_note.configure(
            text="signed out on this computer - your matches stay here and "
                 "in your account", fg=MUTED)

    # one sync at a time: the one at start-up and the one after a game
    # can meet, and two pulling at once could write a game down twice
    _sync_lock = threading.Lock()

    def _sync_at_start(self):
        """Sync once when the app opens, if it's signed in with automatic
        sync on. Every game a sync missed goes up then: a sync sends
        whatever the server doesn't have, not just the newest game."""
        if self.cfg.get("opened_pending"):
            self._report_opened()
        if self.cfg.get("cloud_token") and self.cfg.get("cloud_auto_sync", True):
            self._cloud_sync(quiet=True)

    ALIVE_CHECK_MS = 60 * 60 * 1000

    def _report_alive(self):
        """Once a UTC day: this copy is running, signed in or not
        (cloud.report_alive). Tried again an hour later if it didn't go."""
        import cloud
        from datetime import datetime, timezone
        self.after(self.ALIVE_CHECK_MS, self._report_alive)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.cfg.get("alive_day") == day:
            return
        signed_in = bool(self.cfg.get("cloud_token"))

        def run():
            if cloud.report_alive(self._server(), signed_in):
                self.after(0, done)

        def done():
            self.cfg["alive_day"] = day
            self.settings_mod.save(self.cfg)
        threading.Thread(target=run, daemon=True).start()

    def _report_opened(self):
        """The one "opened for the first time" count (cloud.report_opened),
        tried again at the next start if fullbench.gg can't be reached."""
        import cloud

        def run():
            if cloud.report_opened(self._server()):
                self.after(0, done)

        def done():
            self.cfg.pop("opened_pending", None)
            self.cfg["opened_sent"] = True
            self.settings_mod.save(self.cfg)
        threading.Thread(target=run, daemon=True).start()

    def _cloud_sync(self, quiet=False, on_done=None):
        """on_done(ok) is called on the main thread when the sync ends."""
        import cloud
        token = self.cfg.get("cloud_token")
        if not token:
            if not quiet:
                self.cloud_note.configure(text="sign in first", fg=RED)
            if on_done:
                on_done(None)
            return
        if not quiet:
            self.cloud_note.configure(text="syncing\u2026", fg=MUTED)

        def run():
            with self._sync_lock:
                ok, msg = cloud.sync(self._server(), token, DB_PATH)
            self.log(f"cloud sync: {msg}")
            if ok:
                cloud.report_captures(self._server(), token)
            blocked = cloud.update_required

            def done():
                if hasattr(self, "cloud_note"):
                    self.cloud_note.configure(text=self._hide_email_in(msg),
                                              fg=WIN if ok else RED)
                if on_done:
                    on_done(ok)
                if blocked:
                    # the server is refusing this build: find out what's
                    # current and put the prompt up
                    self._check_for_update(reschedule=False)
                if not ok and "sign in again" in msg:
                    self.cfg["cloud_token"] = ""
                    self.settings_mod.save(self.cfg)
                    self._cloud_state()
                    self._header_state()
                if ok:
                    self.refresh(keep=True)
            self.after(0, done)

        threading.Thread(target=run, daemon=True).start()

    # ---- re-reading old matches after a naming fix
    def _reparse_if_needed(self):
        """
        When an update changes how logs are read or decks are named, run
        every saved log through the new code once, so old matches get the
        corrected names too -- the same as --reparse, but automatic.
        """
        try:
            from ptcgl_parse import PARSER_VERSION
        except ImportError:
            return
        if self.cfg.get("parsed_v", 0) >= PARSER_VERSION:
            return
        self.log("updating old matches for the new deck naming\u2026")

        def run():
            import sqlite3
            msg = None
            try:
                import ptcgl_stats
                c = sqlite3.connect(DB_PATH, timeout=30)
                c.row_factory = sqlite3.Row
                try:
                    ptcgl_stats.reparse(c)
                finally:
                    c.close()
                ok = True
            except Exception as e:
                ok, msg = False, f"{type(e).__name__}: {e}"

            def done():
                if ok:
                    self.cfg["parsed_v"] = PARSER_VERSION
                    self.settings_mod.save(self.cfg)
                    self.log("old matches updated.")
                    self.refresh(keep=True)
                else:
                    self.log(f"couldn't update old matches: {msg}")
            self.after(0, done)

        threading.Thread(target=run, daemon=True).start()

    # ---- updates
    UPDATE_RECHECK_MS = 6 * 60 * 60 * 1000   # the app is often left open
    UPDATE_REMIND_S = 24 * 60 * 60           # "Later" asks again a day on

    def _check_for_update(self, reschedule=True):
        """Ask the server for the current release, off the UI thread."""
        import cloud

        def run():
            info = cloud.check_version(self._server())

            def done():
                if info and (info["newer"] or info["must"]):
                    self._update_info = info
                    self.log(f"update available: {info['latest']} "
                             f"(this is {VERSION})"
                             + (" - syncing paused until updated"
                                if info["must"] else ""))
                    self._header_state()
                    self._show_update()
                elif info:
                    self._update_info = None
                    self._header_state()
            self.after(0, done)

        threading.Thread(target=run, daemon=True).start()
        if reschedule:
            self.after(self.UPDATE_RECHECK_MS, self._check_for_update)

    def _show_update(self, force=False):
        """
        The update prompt: when a new version is found, and again a day
        after "Later" while the app stays open (it's often left running for
        days, and once a run meant some never saw it again), or any time
        from the header button.
        """
        info = self._update_info
        if not info:
            return
        last = self._update_prompted
        if not force and last and last[0] == info["latest"] \
                and time.time() - last[1] < self.UPDATE_REMIND_S:
            return
        self._update_prompted = (info["latest"], time.time())
        if getattr(self, "_update_dlg", None):
            try:
                self._update_dlg.destroy()
            except tk.TclError:
                pass

        dlg = tk.Toplevel(self)
        self._update_dlg = dlg
        dlg.title("Full Bench update")
        self._dialog_icon(dlg)
        dlg.configure(bg=SURFACE)
        dlg.resizable(False, False)
        # A transient window hides along with a minimised parent, and the
        # app is often minimised -- the prompt would never be seen.
        if not self._hidden():
            dlg.transient(self)

        head = tk.Frame(dlg, bg=HEADER)
        head.pack(fill="x")
        tk.Label(head, text=f"Full Bench {info['latest']} is out",
                 bg=HEADER, fg=HEADER_FG,
                 font=semi(13)).pack(anchor="w", padx=18,
                                                      pady=(14, 0))
        tk.Label(head, text=f"You have {VERSION}", bg=HEADER, fg="#a9b6da",
                 font=ui(9)).pack(anchor="w", padx=18,
                                            pady=(0, 12))

        import updater
        can, _why = updater.can_self_update()
        can = can and bool(info.get("download_url") and info.get("sha256"))

        if info["must"]:
            text = ("Syncing is paused until you update. Your matches are "
                    f"safe on this {DEVICE} - they'll all upload once the new "
                    "version is running.\n\nTracking keeps working in the "
                    "meantime.")
        else:
            text = ("A newer version is ready. Tracking and syncing keep "
                    "working either way.")
        if can:
            text += ("\n\nUpdate now downloads it and restarts Full Bench "
                     "- about a minute. Your matches and settings are kept.")
        else:
            text += ("\n\nTo update: download it, quit Full Bench, and "
                     "drag the new Full Bench into Applications, replacing "
                     "the old one. Your matches and settings are kept. "
                     "macOS may ask for Screen Recording and Accessibility "
                     "again the first time the new version runs."
                     if MAC else
                     "\n\nTo update: download it, close Full Bench, and "
                     "replace your old FullBench.exe with the new one. Your "
                     "matches and settings are kept.")
        msg = tk.Label(dlg, text=text, bg=SURFACE, fg=TEXT,
                       font=ui(10), wraplength=400, justify="left")
        msg.pack(anchor="w", padx=18, pady=(14, 6))
        bar = ttk.Progressbar(dlg, mode="determinate", length=400,
                              maximum=100)

        def open_page():
            import webbrowser
            webbrowser.open(info["page"])
            dlg.destroy()

        cancel = threading.Event()
        row = tk.Frame(dlg, bg=SURFACE)
        row.pack(fill="x", padx=18, pady=(8, 16), side="bottom")

        def later():
            cancel.set()
            dlg.destroy()

        later_btn = ttk.Button(row, text="Later", command=later)
        later_btn.pack(side="right")
        page_btn = ttk.Button(row, text="Open download page",
                              style="Go.TButton" if not can else "TButton",
                              command=open_page)
        page_btn.pack(side="right", padx=8)
        go_btn = None

        def update_now():
            go_btn.state(["disabled"])
            page_btn.state(["disabled"])
            later_btn.configure(text="Cancel")
            msg.configure(text="Downloading the new version\u2026")
            bar.pack(anchor="w", padx=18, pady=(4, 4), before=row)

            def progress(done, total):
                def show():
                    if not dlg.winfo_exists():
                        return
                    if total:
                        bar["value"] = 100 * done / total
                        msg.configure(text=f"Downloading the new version"
                                           f"\u2026 {done / 1e6:.0f} of "
                                           f"{total / 1e6:.0f} MB")
                self.after(0, show)

            def run():
                try:
                    path = updater.download(
                        info["download_url"], info["sha256"],
                        info.get("size"), info["latest"],
                        progress=progress, cancel=cancel)
                except updater.UpdateError as e:
                    why = str(e)     # e is gone once the except block ends
                    self.after(0, lambda: failed(why))
                    return
                self.after(0, lambda: install(path))

            threading.Thread(target=run, daemon=True).start()

        def install(path):
            if cancel.is_set():
                return
            msg.configure(text="Restarting Full Bench\u2026")
            later_btn.state(["disabled"])
            self.update_idletasks()
            try:
                updater.install_and_restart(path)
            except updater.UpdateError as e:
                failed(str(e))
                return
            # the new version is starting; this one steps aside
            if self.stop_evt:
                self.stop_evt.set()
            self.after(300, self.destroy)

        def failed(why):
            if not dlg.winfo_exists() or why == "cancelled":
                return
            bar.pack_forget()
            msg.configure(text=f"The update didn't work: {why}.\n\n"
                               f"You can still get it from the download "
                               f"page. Nothing on this {DEVICE} was changed.")
            later_btn.configure(text="Close")
            later_btn.state(["!disabled"])
            page_btn.state(["!disabled"])
            page_btn.configure(style="Go.TButton")

        if can:
            go_btn = ttk.Button(row, text="Update now", style="Go.TButton",
                                command=update_now)
            go_btn.pack(side="right")

        dlg.bind("<Escape>", lambda e: later())
        dlg.bind("<Return>", lambda e: update_now() if can else open_page())
        dlg.protocol("WM_DELETE_WINDOW", later)
        if not self._hidden():
            dlg.geometry(f"+{self.winfo_rootx()+120}+{self.winfo_rooty()+80}")
        dlg.lift()
        dlg.focus_force()

    # ---- game detection
    def _start_game_watch(self):
        try:
            import game_watch
        except ImportError:
            return

        def on_start():
            self.after(0, self._game_started)

        def on_stop():
            self.after(0, self._game_stopped)

        threading.Thread(
            target=lambda: game_watch.watch(on_start=on_start,
                                            on_stop=on_stop),
            daemon=True).start()

    def _game_started(self):
        self._game_up = True
        if hasattr(self, "game_lbl"):
            self.game_lbl.configure(text="\u25cf PTCGL is running", fg=WIN)
        try:
            import game_watch
            seen = game_watch.last_match
        except ImportError:
            seen = ""
        # Naming the window makes a false detection easy to track down.
        self.log(f"PTCGL detected: {seen}." if seen else "PTCGL detected.")
        if self.cfg.get("auto_track_on_game_launch") and not self.stop_evt:
            self.log("auto-starting tracking.")
            self.toggle()

    def _game_stopped(self):
        self._game_up = False
        if hasattr(self, "game_lbl"):
            self.game_lbl.configure(text="\u25cb PTCGL not running", fg=MUTED)
        self.log("PTCGL closed.")
        if self.cfg.get("stop_tracking_on_game_exit") and self.stop_evt:
            self.log("auto-stopping tracking.")
            self.toggle()

    # ------------------------------------------------------------- logic
    def log(self, msg):
        self.log_q.put(f"{datetime.now():%H:%M:%S}  {msg}")

    def _ui(self, fn):
        """Run fn on the window's own thread, soon, without waiting."""
        self.ui_q.put(fn)

    def _pump_ui(self):
        try:
            while True:
                fn = self.ui_q.get_nowait()
                try:
                    fn()
                except Exception as e:
                    self.log(f"window update: {e}")
        except queue.Empty:
            pass
        self.after(50, self._pump_ui)

    def _drain_log(self):
        touched = False
        try:
            while True:
                line = self.log_q.get_nowait()
                self.act.configure(state="normal")
                self.act.insert("end", line + "\n")
                self.act.see("end")
                self.act.configure(state="disabled")
                if "[tracker]" in line:
                    touched = True
                if "MISSED" in line:
                    self.missed += 1
                    self._problem(f"{self.missed} match"
                                  f"{'es' if self.missed != 1 else ''} missed")
                elif " error:" in line or "failed:" in line:
                    self._problem(line.split("  ", 1)[-1][:60])
        except queue.Empty:
            pass
        if touched:
            self.refresh(keep=True)
            new = self._new_local_match()
            syncing = bool(self.cfg.get("cloud_auto_sync")
                           and self.cfg.get("cloud_token"))
            if new is not None and self.prompt:
                self.prompt.hide()          # the match pop-up takes its place
            if new is not None and self.toast and self.cfg.get("match_toast",
                                                                True):
                try:
                    self._toast_hash = new["log_hash"]
                    self.toast.show(new["result"],
                                    new["opponent_archetype"],
                                    new["turns"],
                                    sync="syncing" if syncing else
                                    ("local" if self.cfg.get("cloud_token")
                                     else "signed_out"))
                except Exception as e:
                    self.log(f"pop-up failed: {e}")
            if syncing:
                self._cloud_sync(quiet=True, on_done=self._toast_synced
                                 if new is not None else None)
        self.after(400, self._drain_log)

    # ---- the "match recorded" pop-up
    def _max_local_id(self):
        rows = q("SELECT COALESCE(MAX(id), 0) AS m FROM matches")
        return rows[0]["m"] if rows else 0

    def _new_local_match(self):
        """
        The newest match this computer recorded since the last check, or
        None. Only rows with a saved log file count: matches pulled down
        from another computer by sync have none, and shouldn't pop up
        as if they had just been played here. Ignored matches (nobody
        attacked) don't pop up either.
        """
        rows = q(f"SELECT * FROM matches WHERE id > ? "
                 f"AND COALESCE(raw_path,'') != '' ORDER BY id",
                 (self._last_local_id,))
        if not rows:
            return None
        self._last_local_id = max(r["id"] for r in rows)
        counted = [r for r in rows
                   if (_col(r, "excluded") or "") == ""]
        return counted[-1] if counted else None

    def _toast_synced(self, ok):
        if not self.toast:
            return
        if ok:
            # the sync may have brought fullbench.gg's name for the
            # opponent's deck; show that one, not the app's first guess
            h = getattr(self, "_toast_hash", None)
            rows = q("SELECT opponent_archetype, turns FROM matches "
                     "WHERE log_hash=?", (h,)) if h else []
            if rows:
                self.toast.set_opponent(rows[0]["opponent_archetype"],
                                        rows[0]["turns"])
        self.toast.set_sync("synced" if ok else
                            ("local" if ok is None else "failed"))
        if ok:
            self.refresh(keep=True)          # new names in the table too

    def _count_capture(self, kind, info=None):
        """Count how a game's log was saved (cloud.count_capture), with why
        it couldn't copy it by itself when it couldn't, and update the line
        on the About tab."""
        try:
            import cloud
            cloud.count_capture(kind, info)
        except Exception as e:
            self.log(f"capture count: {e}")
        self._ui(self._capture_line)

    def _capture_line(self):
        lbl = getattr(self, "capture_lbl", None)
        if lbl is None:
            return
        try:
            import cloud
            t = cloud.capture_totals()
        except Exception:
            return
        n = t["auto"] + t["hand"] + t["missed"]
        if not n:
            text = "No games captured in the last 30 days."
        else:
            text = (f"Last 30 days: {t['auto']} game{'s' if t['auto'] != 1 else ''} "
                    f"copied by itself, {t['hand']} copied by you when it asked, "
                    f"{t['missed']} missed.")
        bad = n >= 3 and t["auto"] < 0.8 * n
        if bad:
            text += (" That's more than usual. Tell us on Discord, with "
                     "Developer mode on so the Activity tab shows what happened.")
        lbl.configure(text=text, fg=RED if bad else MUTED)

    def _problem(self, text):
        """
        Report a problem on the title bar.

        Errors used to be visible only in the Activity tab. With that tab
        hidden by default they have to show up somewhere the user is
        actually looking, so the status line turns red and stays that way
        until tracking is restarted.
        """
        self.status.configure(text=f"\u25cf {text}", fg="#ff9d97")
        if not self.cfg.get("developer_mode"):
            self.status.configure(
                text=f"\u25cf {text} - tick Developer mode for detail")

    # ---- macOS permissions
    def _mac_permissions(self):
        """
        macOS asks the user before an app may see another app's window
        (Screen Recording) or click for you (Accessibility). Without both
        the automatic copy can't work; a battle log you copy yourself is
        still recorded. Raises PermissionError naming what's missing.
        """
        import mac_platform
        screen = mac_platform.screen_access()
        clicks = mac_platform.input_access()
        if screen and clicks:
            return
        if not getattr(self, "_mac_asked", False):
            # once per version: an update with a new signature can leave
            # System Settings showing Full Bench allowed while macOS
            # refuses it. Forget the old entry first, so allowing it in
            # System Settings works the first time (no off and on again)
            if self.cfg.get("mac_perm_reset") != VERSION:
                for which, ok in (("screen", screen), ("input", clicks)):
                    if not ok and mac_platform.reset_access(which):
                        self.log(f"macOS permission ({which}) cleared so it "
                                 "can be allowed again.")
                self.cfg["mac_perm_reset"] = VERSION
                try:
                    self.settings_mod.save(self.cfg)
                except Exception:
                    pass
        if not getattr(self, "_mac_asked", False):
            self._mac_asked = True
            # macOS's own requests, then a window saying what they're for
            if not screen:
                mac_platform.screen_access(ask=True)
            if not clicks:
                mac_platform.input_access(ask=True)
            self.after(700, lambda: self._mac_permission_window(screen,
                                                                 clicks))
        missing = [n for n, ok in (("Screen Recording", screen),
                                   ("Accessibility", clicks)) if not ok]
        both = len(missing) > 1
        raise PermissionError(
            " and ".join(missing) + (" aren't" if both else " isn't")
            + " allowed yet. Turn " + ("them" if both else "it") + " on in "
            "System Settings > Privacy & Security, then quit and reopen "
            "Full Bench.")

    def _mac_permission_window(self, screen, clicks):
        import mac_platform
        dlg = tk.Toplevel(self)
        dlg.title("Full Bench needs your OK")
        self._dialog_icon(dlg)
        dlg.configure(bg=SURFACE)
        dlg.resizable(False, False)
        head = tk.Frame(dlg, bg=HEADER)
        head.pack(fill="x")
        tk.Label(head, text=("Two things to allow in System Settings"
                             if not (screen or clicks) else
                             "One thing to allow in System Settings"),
                 bg=HEADER, fg="white", font=semi(13)).pack(
            anchor="w", padx=18, pady=(14, 12))
        rows = [
            ("Screen Recording", screen, "screen",
             "So Full Bench can see the result screen. It only looks at "
             "the Pokémon TCG Live window, and nothing it sees is saved "
             "or sent anywhere."),
            ("Accessibility", clicks, "input",
             "So Full Bench can click Battle Log and the copy icon for "
             "you at the end of a match."),
        ]
        for name, ok, which, why in rows:
            row = tk.Frame(dlg, bg=SURFACE)
            row.pack(fill="x", padx=18, pady=(14, 0))
            tk.Label(row, text=("\u2713 " if ok else "") + name, bg=SURFACE,
                     fg=TEXT, font=semi(11)).pack(anchor="w")
            tk.Label(row, text="Allowed" if ok else why, bg=SURFACE,
                     fg=MUTED, font=ui(9), wraplength=420,
                     justify="left").pack(anchor="w")
            if not ok:
                ttk.Button(row, text="Open System Settings",
                           command=lambda w=which: mac_platform.open_settings(w)
                           ).pack(anchor="w", pady=(6, 0))
        tk.Label(dlg, text="Turn on Full Bench in each list, then restart "
                           "Full Bench. Until then, a battle log you copy "
                           "yourself is still recorded.",
                 bg=SURFACE, fg=MUTED, font=ui(9), wraplength=420,
                 justify="left").pack(anchor="w", padx=18, pady=(16, 0))
        btns = tk.Frame(dlg, bg=SURFACE)
        btns.pack(fill="x", padx=18, pady=14)

        def restart():
            # a new Screen Recording permission counts from the next start
            if mac_platform.relaunch():
                self._mac_quit()
            else:
                messagebox.showinfo(APP_NAME, "Quit Full Bench from the menu "
                                    "bar icon and open it again.", parent=dlg)
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="Restart Full Bench", command=restart).pack(
            side="right", padx=(0, 8))
        dlg.transient(self)
        dlg.lift()

    def toggle(self):
        if self.stop_evt:
            self.stop_evt.set()
            self.stop_evt = None
            self.btn.configure(text="Start tracking")
            self._set_status_line()
            self._header_state()
            self.log("stopped.")
            return

        try:
            import ptcgl_tracker
        except ImportError as e:
            messagebox.showerror("Missing package", f"pip install {e.name}")
            return

        self.stop_evt = threading.Event()

        class Tee:
            def __init__(self, cb):
                self.cb = cb

            def write(self, s):
                s = s.strip()
                if s:
                    self.cb(s)

            def flush(self):
                pass

        def wrap(fn, label):
            def run():
                old = sys.stdout
                sys.stdout = Tee(self.log)
                try:
                    fn()
                except Exception as e:
                    self.log(f"{label} error: {e}")
                finally:
                    sys.stdout = old
            return run

        threading.Thread(target=wrap(
            lambda: ptcgl_tracker.watch_clipboard(
                stop=self.stop_evt,
                ignore_no_attack=self.cfg.get("ignore_no_attack", True)),
            "tracker"), daemon=True).start()
        self.log("clipboard watcher started.")

        def status(text):
            """Progress from the capture thread, shown on the title bar."""
            if text == "captured":
                # copied by itself, unless it had to ask (counted below)
                if not self._asked:
                    self._count_capture("auto")
                self._asked = False
            if text is None or text == "captured":
                self._ui(self._set_status_line)
            elif text == "copy the battle log":
                self._ui(lambda: self.status.configure(
                    text="\u25cf copy the battle log to save this match",
                    fg="#ff8a80"))
            else:
                self._ui(lambda: self.status.configure(
                    text="\u25cf saving battle log\u2026", fg="#ffd76a"))

        def shield(rect, hold_s=None):
            if not self.shield or not self.cfg.get("block_continue", True):
                return
            if rect is None:
                self.shield.hide()
            else:
                self.shield.show(rect, hold_s)

        def cover(rect):
            if not getattr(self, "log_cover", None) \
                    or not self.cfg.get("block_continue", True):
                return
            if rect is None:
                self.log_cover.hide()
            else:
                self.log_cover.show(rect)

        def prompt(state, seconds=None, info=None):
            if state == "waiting":
                self._asked = True
            elif state in ("saved", "missed"):
                self._count_capture("hand" if state == "saved" else "missed",
                                    info)
                if state == "missed":
                    self._asked = False
            if not self.prompt:
                return
            if state == "waiting":
                self.prompt.waiting(seconds)
            elif state == "missed":
                self.prompt.missed()
            else:
                self.prompt.saved()

        try:
            if MAC:
                self._mac_permissions()
            import autocopy
            autocopy.load_templates()
            threading.Thread(target=wrap(
                lambda: autocopy.watch_screen(stop=self.stop_evt,
                                              on_status=status,
                                              on_shield=shield,
                                              on_prompt=prompt,
                                              skip=self.skip_evt,
                                              on_cover=cover),
                "autocopy"), daemon=True).start()
            self.log("screen watcher started.")
        except FileNotFoundError as e:
            self.log(f"auto-copy off: {e}")
        except ImportError as e:
            # e.name is the missing module, when there is one; OpenCV's own
            # loader raises ImportError with no name and the real reason
            # in the message, so show both
            self.log(f"auto-copy off, couldn't load "
                     f"{e.name or 'a package'}: {e}")
        except PermissionError as e:
            self.log(f"auto-copy off: {e}")

        self.btn.configure(text="Stop tracking")
        self._set_status_line()
        self._header_state()

    def refresh(self, keep=False):
        decks = ["All decks"] + decks_used()
        cur = self.deck_filter.get() if keep else "All decks"
        self.deck_filter.configure(values=decks)
        self.deck_filter.set(cur if cur in decks else "All decks")

        sel = self.deck_filter.get()

        d = stats(sel)
        dec = d["w"] + d["l"]

        ignored = q("SELECT COUNT(*) AS n FROM matches WHERE "
                    "COALESCE(excluded,'') <> ''")
        ignored = ignored[0]["n"] if ignored else 0
        note = f"{d['n']} match{'es' if d['n'] != 1 else ''}"
        if sel != "All decks":
            note += f" with {sel}"
        if ignored:
            note += (f"   \u00b7 {ignored} ignored "
                     f"(no attacks made)")
        self.filter_note.configure(text=note)
        self._nudge_state()

        self.card_widgets["record"][0].configure(text=f"{d['w']}-{d['l']}")
        self.card_widgets["record"][1].configure(text=f"{d['n']} recorded")
        # Win rates are colour-coded: at or above 50% green, below red.
        # No data stays white -- 0 matches is not a losing record.
        def wr_colour(w, n):
            if not n:
                return TEXT
            return WIN if (100.0 * w / n) >= 50 else RED

        self.card_widgets["wr"][0].configure(
            text=pct(d["w"], dec), fg=wr_colour(d["w"], dec))
        self.card_widgets["wr"][1].configure(text=f"{dec} decided")
        for k in ("first", "second"):
            n, w = d[k]
            self.card_widgets[k][0].configure(
                text=pct(w, n), fg=wr_colour(w, n))
            self.card_widgets[k][1].configure(text=f"{w}-{n-w}")

        for w in self.form.winfo_children():
            w.destroy()
        if d["recent"]:
            for r in d["recent"]:
                c = WIN if r == "win" else (LOSS if r == "loss" else LINE)
                tk.Frame(self.form, bg=c, width=26, height=26).pack(
                    side="left", padx=3)
        else:
            tk.Label(self.form, text="no matches yet", bg=SURFACE,
                     fg=MUTED).pack(anchor="w")

        t = sorted(d["turns"])
        self.stat_rows["turns"].configure(
            text=f"{t[len(t)//2]} turns" if t else "--")
        pd = avg(d["prizediff"])
        self.stat_rows["pd"].configure(
            text=f"{pd:+.2f}" if pd is not None else "--")
        for key, vals in (("mymull", d["my_mull"]), ("oppmull", d["opp_mull"]),
                          ("mymdraw", d["my_mdraw"]),
                          ("oppmdraw", d["opp_mdraw"])):
            a = avg(vals)
            self.stat_rows[key].configure(
                text=f"{a:.2f}" if a is not None else "--")

        self.tree.delete(*self.tree.get_children())
        rows = sorted(match_rows(sel, include_excluded=True),
                      key=lambda r: -r["id"])
        for r in rows:
            order = {1: "first", 0: "second"}.get(r["went_first"], "?")
            pm, om = _col(r, "player_mulligans"), _col(r, "opponent_mulligans")
            mull = f"{pm}-{om}" if pm is not None else "-"
            excl = _col(r, "excluded")
            self.tree.insert(
                "", "end", iid=str(r["id"]),
                values=(r["captured_at"][:16].replace("T", " "),
                        ("ignored" if excl else (r["result"] or "?")),
                        r["deck_label"] or "unknown",
                        r["opponent"] or "?",
                        r["opponent_archetype"] or "unknown", order,
                        r["turns"] or "?",
                        f"{r['player_prizes_taken']}-{r['opponent_prizes_taken']}",
                        mull),
                tags=("ignored" if excl else (r["result"] or ""),))

        # matchups, restricted to the deck chosen above
        mu_head = "Matchups"
        if sel != "All decks":
            mu_head += f"  \u2014  {sel}"
        self.mu_title.configure(text=mu_head)
        self.mu_tree.delete(*self.mu_tree.get_children())
        agg = defaultdict(lambda: [0, 0])
        rows = [r for r in match_rows(sel)
                if r["result"] in ("win", "loss")]
        rows = [{"k": r["opponent_archetype"], "result": r["result"]}
                for r in rows]
        for r in rows:
            k = r["k"] or "unknown"
            agg[k][0] += 1
            agg[k][1] += (r["result"] == "win")
        for k, (n, w) in sorted(agg.items(), key=lambda kv: (-kv[1][0], kv[0])):
            tag = "good" if (100.0 * w / n) >= 50 else "bad"
            self.mu_tree.insert("", "end",
                                values=(k, f"{w}-{n-w}", pct(w, n), n),
                                tags=(tag,))

    def _tip(self, widget, text):
        def enter(_e):
            widget._tip = tw = tk.Toplevel(widget)
            tw.overrideredirect(True)
            tw.attributes("-topmost", True)
            tk.Label(tw, text=text, bg=PANEL, fg=TEXT, padx=8, pady=4,
                     font=ui(9)).pack()
            x = widget.winfo_rootx()
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            tw.geometry(f"+{x}+{y}")

        def leave(_e):
            tw = getattr(widget, "_tip", None)
            if tw is not None:
                tw.destroy()
                widget._tip = None

        widget.bind("<Enter>", enter)
        widget.bind("<Leave>", leave)

    # ---- battle log viewer
    def _view_log(self):
        """
        Show the selected match's full battle log.

        The file on this PC is used when there is one -- real names, it's
        your own copy. A match synced down from another computer has no
        file here, so the server's copy is fetched instead, where the
        names are already You and Opponent.
        """
        sel = self.tree.selection()
        if not sel:
            self._toast("Select a match first.")
            return
        rows = q("SELECT * FROM matches WHERE id=?", (int(sel[0]),))
        if not rows:
            return
        r = rows[0]
        raw = _col(r, "raw_path")
        if raw and Path(raw).exists():
            try:
                text = Path(raw).read_text(encoding="utf-8",
                                           errors="replace")
            except OSError:
                text = None
            if text:
                self._log_window(r, text, anonymised=False,
                                 path=Path(raw))
                return

        token = self.cfg.get("cloud_token")
        if not token:
            self._toast(f"This match's log isn't on this {DEVICE}. Sign in to "
                        "fetch it from your account.")
            return
        self._toast("fetching the log from your account…")

        def run():
            import cloud
            text = cloud.fetch_log(self._server(), token, r["log_hash"])

            def done():
                if text:
                    self._log_window(r, text, anonymised=True)
                else:
                    self._toast(f"No log for this match on this {DEVICE} or in "
                                "your account.")
            self.after(0, done)

        threading.Thread(target=run, daemon=True).start()

    def _watch_replay(self):
        """
        The selected match's replay on fullbench.gg. Replays are built
        from the game in your account, so this needs one: signed out, the
        sign-in welcome comes up again and says so.
        """
        sel = self.tree.selection()
        if not sel:
            self._toast("Select a match first.")
            return
        rows = q("SELECT log_hash FROM matches WHERE id=?", (int(sel[0]),))
        if not rows or not rows[0]["log_hash"]:
            return
        if not self.cfg.get("cloud_token"):
            self._gate_done = False
            self._maybe_gate()
            n = self._local_games()
            msg = ("Replays are part of a free account. Make one and "
                   + ("this game and the rest come with you." if n > 1
                      else "this game comes with you."))
            gate = getattr(self, "_gate", None)
            if gate is not None and gate.is_open:
                gate.set_status(msg, TEXT)
            else:
                self._toast(msg)
            return
        import webbrowser
        url = f"{self._server().rstrip('/')}/replay/log/{rows[0]['log_hash']}"
        try:
            webbrowser.open(url)
        except Exception:
            self._toast(f"Couldn't open your browser. The replay is at {url}")

    def _toast(self, msg):
        """One-line note under the match list; the log gets it too."""
        self.log(msg)
        lbl = getattr(self, "_toast_lbl", None)
        if lbl is None:
            return
        lbl.configure(text=msg)
        self.after(6000, lambda: lbl.configure(text=""))

    def _log_window(self, r, text, anonymised, path=None):
        from ptcgl_parse import log_view_lines
        lines = log_view_lines(text, anonymise=anonymised)

        dlg = tk.Toplevel(self)
        result = (r["result"] or "?").upper()
        dlg.title(f"Battle log — {result} vs "
                  f"{r['opponent_archetype'] or 'unknown'}")
        self._dialog_icon(dlg)
        dlg.configure(bg=SURFACE)
        dlg.geometry(f"720x760+{self.winfo_rootx()+80}+"
                     f"{self.winfo_rooty()+30}")

        head = tk.Frame(dlg, bg=HEADER)
        head.pack(fill="x")
        tk.Label(head, text=f"{result}   {r['deck_label'] or 'unknown'}  vs  "
                            f"{r['opponent_archetype'] or 'unknown'}",
                 bg=HEADER, fg=HEADER_FG,
                 font=semi(13)).pack(anchor="w", padx=16,
                                                      pady=(12, 0))
        order = {1: "went first", 0: "went second"}.get(r["went_first"], "")
        sub = "  ·  ".join(x for x in (
            (r["captured_at"] or "")[:16].replace("T", " "), order,
            f"{r['turns']} turns" if r["turns"] else "",
            f"prizes {r['player_prizes_taken']}-"
            f"{r['opponent_prizes_taken']}") if x)
        if anonymised:
            sub += "  ·  from your account"
        tk.Label(head, text=sub, bg=HEADER, fg="#a9b6da",
                 font=ui(9)).pack(anchor="w", padx=16,
                                            pady=(0, 12))

        frame = tk.Frame(dlg, bg=SURFACE)
        frame.pack(fill="both", expand=True, padx=16, pady=(12, 4))
        body = tk.Text(frame, bg="#ffffff", fg=TEXT, relief="flat",
                       font=ui(10), wrap="word", padx=14, pady=10,
                       spacing1=1, spacing3=1)
        bar = ttk.Scrollbar(frame, orient="vertical", command=body.yview)
        body.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        body.pack(side="left", fill="both", expand=True)

        body.tag_configure("turn", font=semi(10),
                           foreground=MUTED, spacing1=10, spacing3=3)
        body.tag_configure("turn_you", font=semi(10),
                           foreground=HEADER, spacing1=10, spacing3=3)
        body.tag_configure("turn_opp", font=semi(10),
                           foreground=MUTED, spacing1=10, spacing3=3)
        body.tag_configure("you", foreground=TEXT)
        body.tag_configure("opp", foreground="#3d4766")
        body.tag_configure("line", foreground=TEXT)
        body.tag_configure("detail", foreground=MUTED, lmargin1=18,
                           lmargin2=18, font=ui(9))
        body.tag_configure("cards", foreground=MUTED, lmargin1=30,
                           lmargin2=30, font=ui(9, "italic"))
        body.tag_configure("win", foreground=WIN,
                           font=semi(10))
        body.tag_configure("loss", foreground=LOSS,
                           font=semi(10))

        turn_no = 0
        for kind, t in lines:
            if kind == "gap":
                continue
            if kind in ("turn_you", "turn_opp") or \
                    (kind == "turn" and t != "Setup"):
                turn_no += 1
                t = f"{t.upper()}    ·  turn {turn_no}"
            elif kind == "turn":
                t = t.upper()
            elif kind == "cards":
                t = "• " + t
            body.insert("end", t + "\n", kind)
        body.configure(state="disabled")

        note = tk.Label(dlg, text="", bg=SURFACE, fg=MUTED,
                        font=ui(9))
        note.pack(anchor="w", padx=16)

        def copy_log():
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update()
            note.configure(text="copied", fg=WIN)

        row = tk.Frame(dlg, bg=SURFACE)
        row.pack(fill="x", padx=16, pady=12)
        ttk.Button(row, text="Close", command=dlg.destroy).pack(side="right")
        ttk.Button(row, text="Copy log", command=copy_log).pack(
            side="right", padx=8)
        if path is not None:
            def open_file():
                try:
                    if MAC:
                        import subprocess
                        subprocess.Popen(["open", str(path)])
                    else:
                        import os
                        os.startfile(str(path))   # Windows: default editor
                except Exception as e:
                    note.configure(text=f"couldn't open it: {e}", fg=LOSS)
            ttk.Button(row, text="Open file", command=open_file).pack(
                side="right")

        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.lift()
        dlg.focus_force()

    def _show_detail(self, _evt):
        sel = self.tree.selection()
        if not sel:
            return
        rows = q("SELECT * FROM matches WHERE id=?", (int(sel[0]),))
        if not rows:
            return
        r = rows[0]
        self._detail_id = r["id"]

        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        for label, col in ((f"YOUR DECK  ({r['deck_label'] or 'unknown'})",
                            "player_cards"),
                           (f"THEIR DECK  ({r['opponent_archetype'] or 'unknown'})",
                            "opponent_cards")):
            self.detail.insert("end", label + "\n", "hdr")
            try:
                cards = json.loads(r[col] or "{}")
            except Exception:
                cards = {}
            if not cards:
                self.detail.insert("end", "  (none recorded)\n")
            for name, n in sorted(cards.items(), key=lambda kv: (-kv[1], kv[0])):
                self.detail.insert("end", f"  {n:>2}x  {name}\n")
            self.detail.insert("end", "\n")
        self.detail.insert("end", "MATCH\n", "hdr")
        self.detail.insert("end", f"  result: {r['result']} "
                                  f"({r['win_reason'] or 'unknown'})\n")
        pm, om = _col(r, "player_mulligans"), _col(r, "opponent_mulligans")
        if pm is not None:
            self.detail.insert("end", f"  mulligans: you {pm}, them {om}\n")
            self.detail.insert(
                "end",
                f"  extra cards drawn: you {_col(r, 'player_mulligan_draws')}, "
                f"them {_col(r, 'opponent_mulligan_draws')}\n")
        self.detail.insert("end", f"  attack damage: you {r['player_damage']}, "
                                  f"them {r['opponent_damage']}\n")
        self.detail.insert("end",
                           "\nOnly cards actually played or revealed appear "
                           "here -- this is not a full 60.\n")
        self.detail.configure(state="disabled")


def _selfcheck():
    """FULLBENCH_SELFCHECK=1: load what the screen watcher needs and quit,
    without opening a window. build_mac.py runs the built app this way,
    so a package that didn't make it into the app is caught at build
    time rather than when a match ends."""
    try:
        import cv2
        import numpy
        import autocopy
        if MAC:
            import mac_platform  # noqa: F401
        autocopy.load_templates()
        print(f"selfcheck ok: OpenCV {cv2.__version__}, numpy "
              f"{numpy.__version__}")
        return 0
    except Exception as e:
        print(f"selfcheck failed: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    if os.environ.get("FULLBENCH_SELFCHECK") == "1":
        sys.exit(_selfcheck())
    App().mainloop()
