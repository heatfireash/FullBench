"""
PyInstaller runtime hook for the Mac build (build_mac.py passes it with
--runtime-hook): runs inside the built app before anything else.

OpenCV's own cv2/__init__.py finds its compiled module through a loader
that reads config files and edits sys.path. Inside a built Mac app that
loader trips over itself ("recursion is detected during loading of cv2
binary extensions"). So the compiled module is loaded directly, as cv2,
before the app imports it. If it isn't where it's looked for, nothing is
done and the normal import is left to try.
"""
import glob
import importlib.util
import os
import sys


def _load_cv2():
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(sys.executable)
    found = []
    for pattern in ("cv2/cv2*.so", "cv2/python-3*/cv2*.so", "cv2*.so"):
        found += glob.glob(os.path.join(base, pattern))
    for so in found:
        try:
            spec = importlib.util.spec_from_file_location("cv2", so)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["cv2"] = mod
            spec.loader.exec_module(mod)
            return
        except Exception:
            sys.modules.pop("cv2", None)


_load_cv2()
