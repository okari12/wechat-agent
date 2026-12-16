"""Font checks for Python plotting in a persistent IPython sandbox."""
import ast
import re

# Python code that clearly expects an inline image artifact (plt.show()/savefig/PIL/cv2/turtle).
_PY_IMAGE_CODE_RE = re.compile(
    r"(?:matplotlib|pyplot|seaborn|\bsns\s*\.|\bplt\s*\.|savefig\s*\(|\bPIL\b|Pillow|ImageDraw|Image\.open|"
    r"imshow\s*\(|cv2\s*\.(?:imwrite|imshow|putText|imencode)|turtle\b)"
)

_CJK_TEXT_RE = re.compile(r"[　-〿㐀-䶿一-鿿豈-﫿！-～]")
CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
)
CJK_FONT_FAMILY_FALLBACKS = (
    "Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC",
    "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "Droid Sans Fallback",
    "PingFang SC", "Heiti SC", "Microsoft YaHei", "SimHei", "DejaVu Sans",
)
_CJK_FONT_MISSING_MARKER = "__WECHAT_CJK_FONT_MISSING__"
_CJK_FONT_INIT_FAILED_MARKER = "__WECHAT_CJK_FONT_INIT_FAILED__"
_CJK_FONT_MISSING_RE = re.compile(
    rf"{re.escape(_CJK_FONT_MISSING_MARKER)}|{re.escape(_CJK_FONT_INIT_FAILED_MARKER)}|"
    r"(?:未找到|缺少|缺失|没有|无法找到).{0,12}(?:中文字体|可用字体|中文字形)|"
    r"(?:中文字体|字体|font).{0,24}(?:配置失败|初始化失败|不可用|缺少.{0,4}字形|"
    r"not\s+found|missing|unavailable|cannot\s+(?:find|load)|does\s+not\s+cover|no\s+(?:cjk\s+|chinese\s+)?glyph|"
    r"lacks.{0,20}glyph|unsupported)|"
    r"(?:no\s+(?:available\s+)?cjk\s+font|cjk\s+font.{0,20}(?:not\s+found|missing|unavailable))",
    re.IGNORECASE,
)
_CJK_FONT_BOOTSTRAP = r'''# __WECHAT_CJK_FONT_BOOTSTRAP__
import os as _wc_os

def _wc_font_covers_cjk(path):
    probe = "中文，。！？"
    try:
        from fontTools.ttLib import TTFont
        try:
            _font = TTFont(path, fontNumber=0, lazy=True)
        except TypeError:
            _font = TTFont(path)
        try:
            _cmap = _font.getBestCmap() or {}
        finally:
            try:
                _font.close()
            except Exception:
                pass
        if all(ord(ch) in _cmap for ch in probe):
            return True
    except Exception:
        pass
    try:
        from matplotlib import font_manager as _wc_fm
        _face = _wc_fm.get_font(path)
        if all(_face.get_char_index(ord(ch)) for ch in probe):
            return True
    except Exception:
        pass
    try:
        from matplotlib.ft2font import FT2Font
        _face = FT2Font(path)
        if all(_face.get_char_index(ord(ch)) for ch in probe):
            return True
    except Exception:
        pass
    return False

def _wc_find_font():
    candidates = list(__CANDIDATES__)
    for name in ("WECHAT_CJK_FONT_PATH", "CJK_FONT_PATH"):
        if _wc_os.environ.get(name):
            candidates.insert(0, _wc_os.environ[name])
    for path in candidates:
        if path and _wc_os.path.isfile(path) and _wc_font_covers_cjk(path):
            return path
    hints = ("cjk", "wqy", "wenquanyi", "microhei", "zenhei", "sourcehan", "simhei", "msyh",
             "pingfang", "heiti", "droidsansfallback", "fallback", "uming", "ukai", "kaiti",
             "songti", "fangsong", "yahei")
    for root in ("/usr/share/fonts", "/usr/local/share/fonts", "/opt/fonts"):
        if not _wc_os.path.isdir(root):
            continue
        for dirpath, _, files in _wc_os.walk(root):
            for fname in sorted(files):
                if fname.lower().endswith((".ttf", ".ttc", ".otf")) and any(
                    h in fname.lower() for h in hints
                ):
                    path = _wc_os.path.join(dirpath, fname)
                    if _wc_font_covers_cjk(path):
                        return path
    return ""

if not globals().get("_WECHAT_CJK_RENDERERS"):
    _wc_font_path = _wc_find_font()
    if not _wc_font_path:
        print("__WECHAT_CJK_FONT_MISSING__: 沙箱中未找到覆盖中文字形的可用字体（Noto CJK / 文泉驿等），无法绘制中文。")
        raise RuntimeError("__WECHAT_CJK_FONT_MISSING__: 未找到覆盖中文字形的可用中文字体，请安装 Noto CJK 或文泉驿字体后重试")
    _wc_configured = []
    try:
        import matplotlib as _wc_mpl
        from matplotlib import font_manager as _wc_fm
        _wc_fm.fontManager.addfont(_wc_font_path)
        _wc_family = _wc_fm.FontProperties(fname=_wc_font_path).get_name()
        _wc_fallbacks = [_wc_family] if _wc_family and _wc_family != "DejaVu Sans" else []
        _wc_fallbacks += [f for f in __FAMILIES__ if f not in _wc_fallbacks]
        _wc_mpl.rcParams["font.family"] = "sans-serif"
        _wc_mpl.rcParams["font.sans-serif"] = _wc_fallbacks
        _wc_mpl.rcParams["axes.unicode_minus"] = False
        if (_wc_mpl.rcParams.get("font.family") in ("sans-serif", ["sans-serif"])
                and list(_wc_mpl.rcParams.get("font.sans-serif") or []) == _wc_fallbacks
                and _wc_mpl.rcParams.get("axes.unicode_minus") is False):
            _wc_configured.append("matplotlib")
            globals()["WECHAT_CJK_FONT_FAMILY"] = _wc_family or _wc_fallbacks[0]
    except Exception:
        pass
    try:
        from PIL import ImageFont as _wc_if
        _wc_orig_truetype, _wc_orig_default = _wc_if.truetype, _wc_if.load_default
        _wc_font_cache = {}
        def _wc_covers(path):
            key = str(path)
            if key not in _wc_font_cache:
                _wc_font_cache[key] = bool(path) and _wc_os.path.isfile(key) and _wc_font_covers_cjk(key)
            return _wc_font_cache[key]
        def _wc_truetype(font=None, size=10, *args, **kwargs):
            target = font
            if not target or not _wc_os.path.isfile(str(target)) or not _wc_covers(str(target)):
                target = _wc_font_path
            return _wc_orig_truetype(target, size, *args, **kwargs)
        def _wc_load_default(size=10, *args, **kwargs):
            try:
                return _wc_orig_truetype(_wc_font_path, int(size or 10))
            except Exception:
                return _wc_orig_default(*args, **kwargs)
        _wc_probe_font = _wc_orig_truetype(_wc_font_path, 12)
        if _wc_probe_font is not None:
            _wc_if.truetype, _wc_if.load_default = _wc_truetype, _wc_load_default
            _wc_if._wechat_cjk_patched = True
            _wc_configured.append("pillow")
            globals()["CJK_FONT"] = _wc_load_default()
    except Exception:
        pass
    globals()["_WECHAT_CJK_RENDERERS"] = frozenset(_wc_configured)
    if not _wc_configured:
        print("__WECHAT_CJK_FONT_INIT_FAILED__: 已找到中文字体，但绘图库配置失败，无法保证中文正常显示。")
        raise RuntimeError("__WECHAT_CJK_FONT_INIT_FAILED__: 中文字体配置失败，无法绘制中文图片")
    for _key in ("WECHAT_CJK_FONT_PATH", "CJK_FONT_PATH"):
        _wc_os.environ[_key] = _wc_font_path
        globals()[_key] = _wc_font_path
    globals()["CJK_FONT_FILE"] = _wc_font_path
_wc_required = set(__RENDERERS__)
if not _wc_required.issubset(globals().get("_WECHAT_CJK_RENDERERS", ())):
    raise RuntimeError("__WECHAT_CJK_FONT_INIT_FAILED__: 无法为本次使用的绘图库配置中文字体")
globals()["_WECHAT_CJK_FONT_READY"] = True
'''


def _code_needs_cjk_font_setup(code: str) -> bool:
    if not _PY_IMAGE_CODE_RE.search(code):
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return bool(_CJK_TEXT_RE.search(code))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _CJK_TEXT_RE.search(node.value):
            return True
    return False


def drawing_backends(code: str) -> tuple[str, ...]:
    """A shared kernel can have working fonts for one renderer but not another."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return ()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    required = []
    if names.intersection({"matplotlib", "pyplot", "plt", "seaborn", "sns", "savefig"}):
        required.append("matplotlib")
    if names.intersection({"PIL", "Pillow", "ImageFont", "ImageDraw"}):
        required.append("pillow")
    return tuple(required)


def inject(code: str, candidates: tuple[str, ...]) -> str:
    bootstrap = _CJK_FONT_BOOTSTRAP.replace("__CANDIDATES__", repr(candidates)).replace(
        "__FAMILIES__", repr(CJK_FONT_FAMILY_FALLBACKS)
    )
    bootstrap = bootstrap.replace("__RENDERERS__", repr(drawing_backends(code)))
    lines = code.splitlines(keepends=True)
    header_end = 0
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    if tree is not None:
        body = tree.body
        idx = 0
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            header_end = int(getattr(body[0], "end_lineno", 1) or 1)
            idx = 1
        while idx < len(body):
            node = body[idx]
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                header_end = max(header_end, int(getattr(node, "end_lineno", 0) or 0))
                idx += 1
                continue
            break
    else:
        for idx, line in enumerate(lines):
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("from __future__ import"):
                header_end = idx + 1
                continue
            break
    prefix, suffix = "".join(lines[:header_end]), "".join(lines[header_end:])
    return (prefix + ("\n" if prefix else "")) + bootstrap + "\n" + suffix


def _reports_missing_cjk_font(output: str, error: str, *, injected: bool = False) -> bool:
    text = f"{output}\n{error}"
    if _CJK_FONT_MISSING_RE.search(text) or re.search(r"Glyph \d+ .*missing from (?:current )?font", text, re.I):
        return True
    if not injected:
        return False
    low = text.lower()
    if ("font" in low or "字体" in text) and any(
        marker in low for marker in (
            "not found", "missing", "unavailable", "cannot find", "cannot load",
            "does not cover", "no cjk", "no glyph", "no chinese glyph", "lacks",
            "unsupported", "init failed", "not configured",
        )
    ):
        return True
    return "字体" in text and any(m in text for m in ("未找到", "缺少", "缺失", "无法加载", "不可用", "配置失败", "初始化失败"))
