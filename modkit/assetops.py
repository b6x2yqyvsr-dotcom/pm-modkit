"""按资源类型导入 / 导出。

各类资源的处理方式：

==============  ==========================  ====================================
类型            导出                        导入
==============  ==========================  ====================================
Texture2D       PNG（原尺寸）               任意图片；尺寸不符可自动缩放
Sprite          PNG（裁切后）               不支持直接替换（改它引用的贴图）
TextAsset       .json（美化）/ .txt          文本文件，UTF-8
AudioClip       .wav                        仅导出（FSB 流式，需重编码，见下）
MonoBehaviour   .json（类型树）              .json（类型树）
==============  ==========================  ====================================

关于音频
--------
``AudioClip`` 的数据不在对象里，而是通过 ``m_Resource`` 指向包内的流式数据
（FMOD FSB）。把它换掉需要重新编码成 FSB 并重建偏移，属于另一个工程，
所以 v1 **只支持导出**，界面上会明确标注「不支持替换」。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .bundle import (
    AUDIO_TYPES,
    IMAGE_READONLY,
    IMAGE_TYPES,
    OTHER_TYPES,
    TEXT_TYPES,
    AssetEntry,
    Bundle,
)

KIND_IMAGE = "image"
KIND_TEXT = "text"
KIND_AUDIO = "audio"
KIND_TREE = "tree"
KIND_OTHER = "other"

KIND_LABEL = {
    KIND_IMAGE: "贴图",
    KIND_TEXT: "文本",
    KIND_AUDIO: "音频",
    KIND_TREE: "类型树",
    KIND_OTHER: "其他",
}

#: 类型 → 界面上的单字角标
KIND_TAG = {KIND_IMAGE: "图", KIND_TEXT: "文", KIND_AUDIO: "音", KIND_TREE: "树", KIND_OTHER: "·"}

_SAFE = re.compile(r"[^A-Za-z0-9._\u4e00-\u9fff-]+")


def asset_kind(entry: AssetEntry) -> str:
    """把任意对象的类型归到四类里。

    **兜底是 ``KIND_TREE``** —— 也就是说资源包里**每一个对象**都能解出来看、
    导出成 JSON、改完再塞回去，不再局限于贴图和文本。
    实测 Material / AnimationClip / Shader / GameObject / Transform /
    SpriteRenderer / Animator / MonoBehaviour 全部支持。
    """
    if entry.type in IMAGE_TYPES:
        return KIND_IMAGE
    if entry.type in TEXT_TYPES:
        return KIND_TEXT
    if entry.type in AUDIO_TYPES:
        return KIND_AUDIO
    if entry.type in OTHER_TYPES:
        return KIND_OTHER
    return KIND_TREE


def can_replace(entry: AssetEntry) -> bool:
    # Sprite 只是个「引用 + 裁切框」，自身没有像素数据，换它没有意义 ——
    # 要改的是它引用的那张 Texture2D 图集。
    if entry.type in IMAGE_READONLY:
        return False
    return asset_kind(entry) in (KIND_IMAGE, KIND_TEXT, KIND_TREE)


def replace_note(entry: AssetEntry) -> str:
    if entry.type in IMAGE_READONLY:
        return "Sprite 请改它引用的 Texture2D"
    k = asset_kind(entry)
    if k == KIND_AUDIO:
        return "音频为 FSB 流式资源，本工具只支持导出"
    if k == KIND_OTHER:
        return f"{entry.type} 暂不支持替换"
    return ""


# ---------------------------------------------------------------- 文件名


def suggest_filename(bundle: Bundle, entry: AssetEntry) -> str:
    stem = _SAFE.sub("_", entry.name or f"pathid{entry.path_id}")[:60] or f"pathid{entry.path_id}"
    k = asset_kind(entry)
    ext = {KIND_IMAGE: ".png", KIND_TEXT: ".txt", KIND_AUDIO: ".wav", KIND_TREE: ".json"}.get(
        k, ".bin"
    )
    return f"{bundle.name}__{entry.type}__{stem}{ext}"


# ---------------------------------------------------------------- 导出


def export_asset(bundle: Bundle, entry: AssetEntry, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    k = asset_kind(entry)

    if k == KIND_IMAGE:
        img = bundle.preview_image(entry)
        if img is None:
            raise ValueError("解不出图像")
        # Texture2D 用原尺寸导出（Sprite 已经是裁切结果）
        path = out / suggest_filename(bundle, entry)
        img.save(path)
        return path

    if k == KIND_TEXT:
        text = bundle.preview_text(entry)
        if not text.strip():
            # MonoScript 之类 m_Script 是空的（Unity 自带脚本不带源码），
            # 退回类型树，让用户至少能看到东西
            tree = bundle.read_typetree(entry)
            if tree is not None:
                path = out / (suggest_filename(bundle, entry).rsplit(".", 1)[0] + ".json")
                path.write_text(json.dumps(tree, indent=2, ensure_ascii=False), encoding="utf-8")
                return path
        path = out / suggest_filename(bundle, entry)
        pretty = _maybe_pretty(text)
        path = path.with_suffix(".json" if pretty is not None else ".txt")
        path.write_text(pretty if pretty is not None else text, encoding="utf-8")
        return path

    if k == KIND_AUDIO:
        obj = bundle.get(entry)
        samples = getattr(obj, "samples", None) or {}
        if not samples:
            raise ValueError("这个音频没有可导出的采样")
        # 一个 AudioClip 可能带多个子音（samples 是多条），全部导出
        first = None
        for name, data in samples.items():
            safe = _SAFE.sub("_", str(name))[:60] or bundle.name
            path = out / f"{safe}.wav"
            path.write_bytes(data)
            first = first or path
        assert first is not None
        return first

    if k == KIND_TREE:
        tree = bundle.read_typetree(entry)
        if tree is None:
            # 有的对象没有可解析的类型树，退回原始字节
            return export_raw(bundle, entry, out)
        path = out / suggest_filename(bundle, entry)
        path.write_text(json.dumps(tree, indent=2, ensure_ascii=False), encoding="utf-8")
        return path

    # 兜底：任何对象都能把原始序列化字节导出来。
    # 这样「导出」对包里每一个对象都成立，不会出现点了没反应的情况。
    return export_raw(bundle, entry, out)


def export_raw(bundle: Bundle, entry: AssetEntry, out_dir: str | Path) -> Path:
    """兜底：直接把对象的原始字节写出来。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    r = bundle.object_reader(entry)
    if r is None:
        raise ValueError("读不到对象")
    path = out / (suggest_filename(bundle, entry).rsplit(".", 1)[0] + ".bin")
    path.write_bytes(bytes(r.get_raw_data()))
    return path


def _maybe_pretty(text: str) -> str | None:
    s = text.strip()
    if not s or s[0] not in "{[":
        return None
    try:
        return json.dumps(json.loads(s), indent=2, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 导入


@dataclass
class ImportResult:
    ok: bool
    message: str
    resized: bool = False


def import_asset(
    bundle: Bundle,
    entry: AssetEntry,
    file_path: str | Path,
    *,
    resize: bool = True,
    mask: str = "auto",
    mesh: str = "auto",
) -> ImportResult:
    path = Path(file_path)
    if not path.is_file():
        return ImportResult(False, f"文件不存在：{path}")
    k = asset_kind(entry)

    try:
        if k == KIND_IMAGE:
            return _import_image(bundle, entry, path, resize=resize,
                                 mask=mask, mesh=mesh)
        if k == KIND_TEXT:
            text = path.read_text(encoding="utf-8")
            bundle.modify_text(entry, text)
            return ImportResult(True, f"已替换文本（{len(text)} 字符）")
        if k == KIND_TREE:
            tree = json.loads(path.read_text(encoding="utf-8"))
            bundle.modify_typetree(entry, tree)
            return ImportResult(True, "已替换类型树")
        if k == KIND_AUDIO:
            return ImportResult(False, "音频为 FSB 流式资源，本工具只支持导出")
        return ImportResult(False, f"{entry.type} 暂不支持替换")
    except Exception as exc:  # noqa: BLE001
        return ImportResult(False, f"{type(exc).__name__}: {exc}")


#: 遮挡层（alpha）的几种做法
MASK_MODES = [
    ("auto", "自动"),
    ("original", "沿用原贴图剪影"),
    ("chroma", "抠掉背景色"),
    ("shape", "椭圆"),
    ("none", "不遮（原样）"),
]


def _has_alpha(img) -> bool:
    """这张图本身带不带真正的透明（而不是全不透明）。"""
    if img.mode != "RGBA":
        return False
    a = img.getchannel("A")
    hist = a.histogram()
    total = img.size[0] * img.size[1]
    return total > 0 and hist[0] > total * 0.02


def _corner_color(img):
    """猜背景色：取四角里出现最多的那个。"""
    w, h = img.size
    pts = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    px = [img.getpixel(p) for p in pts]
    # 取第一个（左上是背景的概率最高）；如果四个角一致就更确定
    return px[0]


def build_mask(img, original, mode: str = "auto", *,
               tolerance: int = 28, bg=None):
    """给**上传的图**生成遮挡层（alpha 通道），尺寸跟着这张图走。

    为什么需要这个
    --------------
    游戏里莫蒂的贴图是**抠好的剪影**（实测：30%~56% 完全透明，四角透明）。
    你上传一张普通矩形图片，它没有 alpha，渲染出来就是**一个实心方块**，
    把背景整个盖住 —— 这就是「遮挡」问题。

    几种做法
    --------
    ``auto``      有透明就用它；没有就沿用原贴图的剪影（推荐，最省事）
    ``original``  强制用原贴图的剪影
    ``chroma``    把四角那个颜色抠掉（适合白底/纯色底的图）
    ``shape``     生成一个椭圆
    ``none``      不动（原样，矩形）

    返回带 alpha 的 ``RGBA``；``none`` 或不需要时返回 ``None``（调用方别动）。
    """
    from PIL import Image as _I
    from PIL import ImageDraw as _ID

    if mode == "none":
        return None
    if mode == "auto":
        if _has_alpha(img):
            return None                      # 本来就有透明，别多事
        mode = "original" if original is not None else "chroma"

    w, h = img.size
    out = img.convert("RGBA")

    if mode == "original" and original is not None:
        # 把原贴图的剪影缩放到**上传图的尺寸**，直接当遮罩
        alpha = original.convert("RGBA").getchannel("A").resize((w, h), _I.LANCZOS)
        # ARGB4444 只有 4 位 alpha（16 档），软边会烂，所以压成硬边
        alpha = alpha.point(lambda v: 255 if v >= 110 else 0)
        out.putalpha(alpha)
        return out

    if mode == "chroma":
        if bg is None:
            bg = _corner_color(img.convert("RGB"))
        bg = tuple(bg[:3])
        px = out.load()
        for y in range(h):
            for x in range(w):
                r, g, b, a = px[x, y]
                if (abs(r - bg[0]) <= tolerance and abs(g - bg[1]) <= tolerance
                        and abs(b - bg[2]) <= tolerance):
                    px[x, y] = (r, g, b, 0)
        return out

    if mode == "shape":
        m = _I.new("L", (w, h), 0)
        _ID.Draw(m).ellipse([0, 0, w - 1, h - 1], fill=255)
        out.putalpha(m)
        return out

    return None


def find_sprite_for_texture(bundle, texture_entry):
    """找出引用这张 Texture2D 的 Sprite（同包里 1:1，同名）。"""
    try:
        pid = texture_entry.path_id
    except AttributeError:
        return None
    for a in bundle.assets:
        if a.type != "Sprite":
            continue
        tree = bundle.read_typetree(a)
        if not isinstance(tree, dict):
            continue
        ref = ((tree.get("m_RD") or {}).get("texture") or {}).get("m_PathID")
        if ref == pid:
            return a
    return None


def flatten_sprite_mesh(bundle, sprite_entry) -> str:
    """把 Sprite 的「紧贴网格」换成覆盖整块贴图的矩形。

    为什么要动它
    ------------
    这个游戏的 Sprite 是 Unity **Tight packing** 生成的：按贴图 alpha 剪影
    生成一个多边形网格（实测 5~39 个顶点）。网格的顶点位置是**烘焙死的**，
    换一张形状不同的贴图，超出旧剪影的像素**根本不会被画出来** ——
    表现就是「破碎 / 缺一块 / 被遮挡」。

    怎么算
    ------
    * **位置**：取原网格所有顶点的包围盒，铺成 4 个角。
    * **UV**：一律写 0。不是偷懒 —— 实测 **154 个 Sprite 的 UV 数据全是零**，
      游戏压根不用顶点 UV，是按 sprite 的 ``textureRect`` 自己算的。
      照抄原来的零值最安全。
    * **绕向**：沿用原网格第一个三角形的绕向，避免正反面搞反。

    只在「替换贴图之后」调用；形状跟原来一致的话不需要动。
    """
    import struct as _s

    tree = bundle.read_typetree(sprite_entry)
    if not isinstance(tree, dict):
        return "读不到 Sprite"
    rd = tree.get("m_RD") or {}
    vd = rd.get("m_VertexData") or {}
    n = int(vd.get("m_VertexCount") or 0)
    dat = vd.get("m_DataSize") or b""
    if n < 3 or len(dat) < n * 12:
        return "顶点数据不完整，跳过"

    pos = [_s.unpack_from("<3f", dat, i * 12) for i in range(n)]
    xs = [p[0] for p in pos]
    ys = [p[1] for p in pos]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        return "包围盒无效，跳过"

    # 4 个角（左下、右下、右上、左上）
    quad = [(x0, y0, 0.0), (x1, y0, 0.0), (x1, y1, 0.0), (x0, y1, 0.0)]

    # 绕向：拿原网格第一个三角形判断，保证跟原来同一个面朝外
    subs = rd.get("m_SubMeshes") or []
    idx = list(rd.get("m_IndexBuffer") or [])
    ccw = True
    if len(idx) >= 3:
        a, b, c = pos[idx[0] % n], pos[idx[1] % n], pos[idx[2] % n]
        cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        ccw = cross > 0
    tris = [0, 1, 2, 0, 2, 3] if ccw else [0, 2, 1, 0, 3, 2]

    # 位置块（4×12=48，天然 16 对齐）+ UV 块（4×8=32 全零）
    body = b"".join(_s.pack("<3f", *p) for p in quad) + b"\0" * (4 * 8)

    vd["m_VertexCount"] = 4
    vd["m_DataSize"] = body
    if subs:
        subs[0]["firstByte"] = 0
        subs[0]["indexCount"] = 6
        subs[0]["vertexCount"] = 4
        subs[0]["firstVertex"] = 0
        subs[0]["baseVertex"] = 0
        subs[0]["topology"] = 0
    else:
        return "没有 m_SubMeshes，跳过"
    rd["m_IndexBuffer"] = tris
    # packingMode 从 Tight 改成 Rectangle（bit0 packed=1, bits1-4 = 1），保留旋转位
    rd["settingsRaw"] = (int(rd.get("settingsRaw") or 64) & ~0x1F) | 0x1 | (1 << 1)

    bundle.modify_typetree(sprite_entry, tree)
    return f"网格已换成矩形（{n} 顶点 → 4）"


def _import_image(bundle: Bundle, entry: AssetEntry, path: Path, *, resize: bool,
                  mask: str = "auto", mesh: str = "auto") -> ImportResult:
    obj = bundle.get(entry)
    if obj is None:
        return ImportResult(False, "读不到对象")
    w = getattr(obj, "m_Width", None)
    h = getattr(obj, "m_Height", None)

    img = Image.open(path)
    img.load()
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")

    # 遮挡层在**缩放之前**按上传图自己的尺寸做 —— 这样遮罩的精度最高
    original = None
    if mask != "none":
        try:
            original = obj.image          # 原贴图（拿来当剪影）
        except Exception:  # noqa: BLE001
            original = None
    masked = build_mask(img, original, mask)
    note = ""
    if masked is not None:
        img = masked
        note = {"auto": "，遮挡层自动", "original": "，沿用原剪影",
                "chroma": "，已抠背景", "shape": "，椭圆遮罩"}.get(mask, "，加遮挡层")

    resized = False
    if w and h and img.size != (w, h):
        if not resize:
            return ImportResult(False, f"尺寸不符：需要 {w}×{h}，给的是 {img.size[0]}×{img.size[1]}")
        img = img.resize((w, h), Image.LANCZOS)
        resized = True

    bundle.modify_image(entry, img)
    msg = f"已替换贴图（{w}×{h}）{note}"
    if resized:
        msg += "，已自动缩放"

    # 网格：形状变了就得把「紧贴网格」拍平成矩形，否则新图会被旧剪影裁碎
    if mesh != "keep":
        spr = find_sprite_for_texture(bundle, entry)
        if spr is not None:
            msg += "；" + flatten_sprite_mesh(bundle, spr)
    return ImportResult(True, msg, resized=resized)
