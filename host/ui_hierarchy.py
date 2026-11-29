"""L2: read-only UI hierarchy -> exact bounds, and window focus for assertions.

Why this exists (2026-11-29 first real-device task): every tap coordinate was
chosen by looking at a screenshot with a vision model. HID landing was accurate
(2.86 px error, calibration k=2.03973) but the folder never opened -- the
*chosen point* was wrong, not the pointing. `tap` also returned ok without any
evidence the UI responded.

`UiHierarchy` uses two READ-ONLY adb diagnostics:
  * `uiautomator dump /dev/tty` -> the view tree with exact `bounds` in
    physical pixels (1080x2376, `SCRCPY_MAX_SIZE=0` keeps them unscaled);
  * `dumpsys window` -> `mCurrentFocus` for "did the app actually open?"
    assertions.
Neither injects an input event. All tap/swipe/key traffic still goes out as
BLE HID reports from the ESP32 (see AGENTS.md §1).

Mock/offline callers can inject a `runner` so the whole selector + assertion
policy is deterministic and CI-friendly.
"""
from __future__ import annotations

import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import config as C

BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
FOCUS = re.compile(r"mCurrentFocus=.*?([A-Za-z0-9_.]+)/([A-Za-z0-9_.]+)")


@dataclass
class Node:
    text: str = ""
    resource_id: str = ""
    content_desc: str = ""
    class_name: str = ""
    package: str = ""
    clickable: bool = False
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.bounds
        return ((l + r) // 2, (t + b) // 2)

    def as_dict(self) -> dict:
        return {"text": self.text, "resourceId": self.resource_id,
                "contentDesc": self.content_desc, "className": self.class_name,
                "package": self.package, "clickable": self.clickable,
                "bounds": list(self.bounds), "center": list(self.center)}


class UiHierarchy:
    def __init__(self, adb: str | Path | None = None, *,
                 runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
                 mock: bool = False) -> None:
        self.adb = str(adb or C.ADB)
        self._runner = runner or self._run
        self.mock = mock
        # Offline state machine: lets the L3/L4 regression prove that an
        # action actually changed the UI (tap the icon -> focus switches to
        # aweme). Never used on a real device -- `mock` is False there.
        self._mock_xml = _MOCK_XML
        self._mock_focus = (_MOCK_PACKAGE, _MOCK_ACTIVITY)

    def apply_action(self, action: str, args: dict) -> None:
        """Offline-only: advance the synthetic UI after a dispatched tool.

        Called by DeviceSession after `Runtime.call`. On real hardware this is
        a no-op because `self.mock` is False.
        """
        if not self.mock:
            return
        if action == "press_button" and str(args.get("button", "")).upper() == "HOME":
            self._mock_xml = _MOCK_XML
            self._mock_focus = (_MOCK_PACKAGE, _MOCK_ACTIVITY)
            return
        if action in ("tap", "longpress"):
            x, y = int(args.get("x", -1)), int(args.get("y", -1))
            # Pick the SMALLEST clickable node containing the point: the
            # full-screen container also "contains" every tap and would
            # otherwise swallow the icon hit.
            hits = []
            for n in self.parse(self._mock_xml):
                l, t, r, b = n.bounds
                if n.clickable and l <= x <= r and t <= y <= b:
                    hits.append(((r - l) * (b - t), n))
            if not hits:
                return
            _, node = min(hits, key=lambda h: h[0])
            if "抖音" in node.text:
                self._mock_xml = _MOCK_AWEME_XML
                self._mock_focus = ("com.ss.android.ugc.aweme",
                                    ".main.MainActivity")
            elif "搜索" in node.text:
                self._mock_xml = _MOCK_SEARCH_XML
            return

    def _run(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        # stdin=DEVNULL is mandatory: an inherited EOF kills `adb shell` and
        # the dump comes back empty (see AGENTS.md §9).
        return subprocess.run([self.adb, *args], capture_output=True,
                              timeout=timeout, check=False,
                              stdin=subprocess.DEVNULL)

    # --- raw read-only diagnostics -------------------------------------------
    def dump_xml(self) -> str:
        if self.mock:
            return self._mock_xml
        r = self._runner(["exec-out", "uiautomator", "dump", "/dev/tty"],
                         C.UI_DUMP_TIMEOUT_S)
        out = r.stdout.decode("utf-8", "replace") if isinstance(r.stdout, bytes) \
            else str(r.stdout or "")
        # `uiautomator dump` prints "UI hierchary dumped to: ..." before the
        # XML on some builds. Strip everything before the declaration/root.
        i = out.find("<?xml")
        if i < 0:
            i = out.find("<hierarchy")
        if i < 0:
            raise RuntimeError(f"uiautomator dump returned no XML: {out[:200]!r}")
        out = out[i:]
        # Real devices (ColorOS / Android 13+) append a status line AFTER the
        # closing root: "</hierarchy>UI hierchary dumped to: /dev/tty\n".
        # ET.fromstring() rejects that as "junk after document element", and
        # the offline mock tree is clean so no unit test ever caught it. Cut
        # at the closing root before parsing (verified on real hardware).
        end = out.find("</hierarchy>")
        if end >= 0:
            out = out[:end + len("</hierarchy>")]
        return out

    def focus(self) -> dict:
        if self.mock:
            return {"package": self._mock_focus[0],
                    "activity": self._mock_focus[1],
                    "raw": f"mCurrentFocus=Window{{x u0 "
                           f"{self._mock_focus[0]}/{self._mock_focus[1]}}}"}
        r = self._runner(["shell", "dumpsys", "window"], C.FOCUS_TIMEOUT_S)
        out = r.stdout.decode("utf-8", "replace") if isinstance(r.stdout, bytes) \
            else str(r.stdout or "")
        # Parse ONLY the mCurrentFocus line. Searching the whole dumpsys
        # output let FOCUS pick a package from a DIFFERENT line (mFocusedApp
        # or a stale window), so during an app transition "mCurrentFocus=null"
        # could still report aweme and wrongly satisfy a done_when check --
        # the one-shot --plan run showed ok=True with actual="mCurrentFocus=null".
        line = next((l.strip() for l in out.splitlines()
                     if "mCurrentFocus" in l), "")
        m = FOCUS.search(line)
        if not m:
            return {"package": None, "activity": None, "raw": line}
        return {"package": m.group(1), "activity": m.group(2), "raw": line}

    # --- parsing / selection -------------------------------------------------
    @staticmethod
    def parse(xml_text: str) -> list[Node]:
        root = ET.fromstring(xml_text)
        nodes: list[Node] = []
        for el in root.iter():
            raw = el.attrib.get("bounds", "")
            m = BOUNDS.search(raw)
            if not m:
                continue
            nodes.append(Node(
                text=el.attrib.get("text", ""),
                resource_id=el.attrib.get("resource-id", ""),
                content_desc=el.attrib.get("content-desc", ""),
                class_name=el.attrib.get("class", ""),
                package=el.attrib.get("package", ""),
                clickable=el.attrib.get("clickable", "false") == "true",
                bounds=tuple(int(x) for x in m.groups()),  # type: ignore[arg-type]
            ))
        return nodes

    def nodes(self) -> list[Node]:
        return self.parse(self.dump_xml())

    def find(self, *, text: str = "", resource_id: str = "",
             content_desc: str = "", package: str = "",
             clickable: bool | None = None,
             index: int | None = None) -> Node | None:
        """Selector over the live tree. All terms are substring matches (AND).

        Real launcher trees repeat the same label on a full-screen container,
        a TextView label and the icon itself. `index=0` picked the container:
        the first real-device verification resolved 文件夹：常用应用 to
        (786,1006) -- the centre of a 2x2 grid container -- and opened
        Toutiao instead of the folder. With no explicit `index`, prefer the
        SMALLEST CLICKABLE hit (the actual tappable widget); fall back to the
        smallest hit overall so `node_present` still sees plain text nodes.
        Callers that really want ordering can pass `index` explicitly.
        """
        hits = []
        for n in self.nodes():
            if text and text not in n.text:
                continue
            if resource_id and resource_id not in n.resource_id:
                continue
            if content_desc and content_desc not in n.content_desc:
                continue
            if package and package not in n.package:
                continue
            if clickable is not None and n.clickable != clickable:
                continue
            hits.append(n)
        if not hits:
            return None
        if index is not None:
            return hits[index] if index < len(hits) else None

        def area(n: Node) -> int:
            l, t, r, b = n.bounds
            return (r - l) * (b - t)

        clickable_hits = [n for n in hits if n.clickable]
        return min(clickable_hits or hits, key=area)

    def center_of(self, selector: dict) -> tuple[int, int] | None:
        """Resolve a selector to a PHYSICAL-PIXEL point, never an eyeball."""
        n = self.find(**selector)
        if n is None:
            return None
        x, y = n.center
        if not (0 <= x < C.SCREEN_W and 0 <= y < C.SCREEN_H):
            return None
        return x, y


_MOCK_PACKAGE = "com.example.launcher"
_MOCK_ACTIVITY = ".MainActivity"
# Deterministic offline tree: a "抖音" app icon and a search box, with exact
# bounds in the physical 1080x2376 domain. Used by scripts/l1l4-probe.py.
_MOCK_XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
 <node index="0" text="" resource-id="com.example.launcher:id/workspace"
       class="android.view.ViewGroup" package="com.example.launcher"
       clickable="false" bounds="[0,0][1080,2376]"/>
 <node index="1" text="抖音" resource-id="com.example.launcher:id/icon_douyin"
       class="android.widget.TextView" package="com.example.launcher"
       clickable="true" bounds="[330,900][450,1060]"/>
 <node index="2" text="搜索" resource-id="com.ss.android.ugc.aweme:id/search"
       class="android.widget.EditText" package="com.ss.android.ugc.aweme"
       clickable="true" bounds="[100,180][900,280]"/>
 <node index="3" text="常用应用" resource-id="com.example.launcher:id/folder"
       class="android.widget.TextView" package="com.example.launcher"
       clickable="true" bounds="[620,1400][800,1500]"/>
</hierarchy>"""

_MOCK_AWEME_XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
 <node index="0" text="" resource-id="com.ss.android.ugc.aweme:id/root"
       class="android.view.ViewGroup" package="com.ss.android.ugc.aweme"
       clickable="false" bounds="[0,0][1080,2376]"/>
 <node index="1" text="搜索" resource-id="com.ss.android.ugc.aweme:id/search"
       class="android.widget.EditText" package="com.ss.android.ugc.aweme"
       clickable="true" bounds="[100,180][900,280]"/>
 <node index="2" text="推荐" resource-id="com.ss.android.ugc.aweme:id/tab"
       class="android.widget.TextView" package="com.ss.android.ugc.aweme"
       clickable="true" bounds="[430,300][650,380]"/>
</hierarchy>"""

_MOCK_SEARCH_XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
 <node index="0" text="" resource-id="com.ss.android.ugc.aweme:id/search_root"
       class="android.view.ViewGroup" package="com.ss.android.ugc.aweme"
       clickable="false" bounds="[0,0][1080,2376]"/>
 <node index="1" text="漂白" resource-id="com.ss.android.ugc.aweme:id/query"
       class="android.widget.EditText" package="com.ss.android.ugc.aweme"
       clickable="true" bounds="[100,180][900,280]"/>
 <node index="2" text="搜索" resource-id="com.ss.android.ugc.aweme:id/submit"
       class="android.widget.Button" package="com.ss.android.ugc.aweme"
       clickable="true" bounds="[860,180][1040,280]"/>
</hierarchy>"""
