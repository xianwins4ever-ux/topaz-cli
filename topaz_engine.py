"""Topaz Video AI engine — 官方 ffmpeg + tvai 滤镜的薄封装。

设计原则
--------
* 零第三方依赖（纯标准库），可以拿裸 Python 直接跑。
* 不重写任何引擎：所有推理都交给 Topaz 自带的 ffmpeg.exe 与 tvai 滤镜。
* 全参数暴露：tvai_up / tvai_fi / tvai_stb 的每一个 AVOption 都能指定。
* 干跑优先：任何任务都能先 build 出命令行给用户看，再决定是否执行。

环境前提（脚本会自动探测，也可用环境变量覆盖）
---------------------------------------------
TOPAZ_APP_DIR      Topaz Video AI 安装目录
TOPAZ_MODELS_DIR   模型定义目录（models/*.json）

注意：Topaz 的 ffmpeg 编译时未启用 libx264，输出 H.264/HEVC 必须走
h264_nvenc / hevc_nvenc / *_qsv / *_amf / prores_ks / libvpx-vp9 / libaom-av1。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

DEFAULT_APP_DIRS = [
    r"C:\Program Files\Topaz Labs LLC\Topaz Video AI",
    r"C:\Program Files (x86)\Topaz Labs LLC\Topaz Video AI",
    r"/Applications/Topaz Video AI.app/Contents/MacOS",
]

DEFAULT_MODEL_DIRS = [
    r"C:\ProgramData\Topaz Labs LLC\Topaz Video AI\models",
    r"C:\ProgramData\Topaz Labs LLC\topaz video ai\models",
    os.path.expandvars(r"%LOCALAPPDATA%\Topaz Labs LLC\Topaz Video AI\models"),
    os.path.expanduser("~/Library/Application Support/Topaz Labs LLC/Topaz Video AI/models"),
]

# modelType → (滤镜名, 人类可读类别)
MODEL_TYPES: dict[int, tuple[str, str]] = {
    1: ("tvai_up", "upscale"),
    2: ("tvai_fi", "interpolate"),
    3: ("tvai_pe", "estimate"),
    4: ("tvai_cpe", "pose"),
    5: ("tvai_stb", "stabilize"),
}

# 顶层 AVOption 白名单（防止把拼写错误静默吞掉）
UP_OPTS = [
    "model", "scale", "w", "h", "device", "instances", "download", "vram",
    "estimate", "preblur", "noise", "details", "halo", "blur", "compression",
    "prenoise", "grain", "gsize", "kcolor", "blend", "parameters",
]
FI_OPTS = ["model", "device", "instances", "download", "vram", "slowmo", "rdt", "fps", "parameters"]
STB_OPTS = [
    "model", "device", "instances", "download", "vram", "full", "filename", "rst", "wst",
    "postFlight", "ws", "csx", "csy", "smoothness", "cache", "dof", "roll", "reduce",
]
PE_OPTS = ["model", "download"]
CPE_OPTS = ["model", "filename", "device", "download", "parameters"]

OPTS_BY_FILTER = {
    "tvai_up": UP_OPTS,
    "tvai_fi": FI_OPTS,
    "tvai_stb": STB_OPTS,
    "tvai_pe": PE_OPTS,
    "tvai_cpe": CPE_OPTS,
}

# 缺 libx264，给出可执行的替代建议
SOFTWARE_H264_HINT = (
    "Topaz 自带 ffmpeg 未编译 libx264/libx265。请改用 hevc_nvenc / h264_nvenc（NVIDIA）、"
    "hevc_qsv / h264_qsv（Intel）、hevc_amf / h264_amf（AMD）、prores_ks 或 libvpx-vp9。"
)


# --------------------------------------------------------------------------- #
# 探测
# --------------------------------------------------------------------------- #

@dataclass
class TopazEnv:
    """一次探测的结果：可执行文件路径 + 模型目录。"""

    app_dir: Path
    ffmpeg: Path
    ffprobe: Path
    models_dir: Path | None
    ffmpeg_version: str = ""
    filters: list[str] = field(default_factory=list)

    def child_env(self) -> dict[str, str]:
        """给子进程用的环境变量：Topaz 靠这两个变量定位模型。"""
        env = os.environ.copy()
        if self.models_dir:
            env["TVAI_MODEL_DIR"] = str(self.models_dir)
            env["TVAI_MODEL_DATA_DIR"] = str(self.models_dir)
        env["PATH"] = f"{self.app_dir}{os.pathsep}{env.get('PATH', '')}"
        return env

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("app_dir", "ffmpeg", "ffprobe", "models_dir"):
            d[k] = str(d[k]) if d[k] else None
        return d


def _first_existing(paths: Iterable[str | None]) -> Path | None:
    for p in paths:
        if not p:
            continue
        path = Path(os.path.expandvars(os.path.expanduser(str(p))))
        if path.exists():
            return path
    return None


def discover(app_dir: str | os.PathLike[str] | None = None,
             models_dir: str | os.PathLike[str] | None = None) -> TopazEnv:
    """定位 Topaz ffmpeg / ffprobe / models，并读出滤镜支持。"""
    env_app = app_dir or os.environ.get("TOPAZ_APP_DIR")
    found_app = _first_existing([env_app, *DEFAULT_APP_DIRS])

    if found_app is None:
        # 兜底：让 PATH 里的 ffmpeg 顶上（可能不是 Topaz 版，后面会校验 tvai 滤镜）
        which = shutil.which("ffmpeg")
        if not which:
            raise TopazError(
                "找不到 Topaz Video AI。请确认已安装，或用环境变量 TOPAZ_APP_DIR 指定安装目录。"
            )
        found_app = Path(which).parent
        ffmpeg = Path(which)
    else:
        ffmpeg = found_app / "ffmpeg.exe"
        if not ffmpeg.exists():
            alt = found_app / "ffmpeg"
            if alt.exists():
                ffmpeg = alt
            else:
                raise TopazError(f"{found_app} 下没有 ffmpeg，Topaz 安装可能损坏。")

    ffprobe = ffmpeg.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if not ffprobe.exists():
        ffprobe = ffmpeg.with_name("ffprobe")

    env_models = models_dir or os.environ.get("TOPAZ_MODELS_DIR")
    found_models = _first_existing([env_models, *DEFAULT_MODEL_DIRS])

    env = TopazEnv(
        app_dir=found_app,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe if ffprobe.exists() else ffmpeg,
        models_dir=found_models,
    )

    # 版本 + 滤镜清单
    try:
        out = subprocess.run([str(ffmpeg), "-hide_banner", "-version"],
                             capture_output=True, text=True, timeout=30,
                             env=env.child_env()).stdout
        m = re.search(r"ffmpeg version (\S+)", out)
        env.ffmpeg_version = m.group(1) if m else ""
    except Exception:
        pass

    try:
        out = subprocess.run([str(ffmpeg), "-hide_banner", "-filters"],
                             capture_output=True, text=True, timeout=30,
                             env=env.child_env()).stdout
        env.filters = sorted({m.group(1) for m in re.finditer(r"^\s*\S+\s+(tvai_\w+)", out, re.M)})
    except Exception:
        env.filters = []

    return env


class TopazError(RuntimeError):
    """可预期错误（参数错、找不到文件、编码器不支持）。"""


def require_tvai(env: TopazEnv) -> None:
    missing = [f for f in ("tvai_up", "tvai_fi") if f not in env.filters]
    if missing:
        raise TopazError(
            f"当前 ffmpeg 不含 {missing} 滤镜（{env.ffmpeg}）。"
            "请确认 TOPAZ_APP_DIR 指向 Topaz Video AI 安装目录，而不是系统 ffmpeg。"
        )


# --------------------------------------------------------------------------- #
# 模型目录
# --------------------------------------------------------------------------- #

_model_cache: list[dict[str, Any]] | None = None


def load_models(env: TopazEnv, refresh: bool = False) -> list[dict[str, Any]]:
    """读 models/*.json，返回全部模型定义（含支持的专属参数与取值范围）。"""
    global _model_cache
    if _model_cache is not None and not refresh:
        return _model_cache

    if not env.models_dir or not env.models_dir.exists():
        raise TopazError(
            f"模型目录不存在：{env.models_dir}。请先用 GUI 打开一次 Topaz Video AI 让它生成模型定义，"
            "或用环境变量 TOPAZ_MODELS_DIR 指定。"
        )

    skip = {"audio-codecs.json", "benchmarks.json", "model-recommendation-rules.json"}
    models: list[dict[str, Any]] = []
    for f in sorted(env.models_dir.glob("*.json")):
        if f.name in skip:
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or "shortName" not in d:
            continue
        mtype = d.get("modelType")
        filt, kind = MODEL_TYPES.get(int(mtype), ("", "unknown")) if mtype is not None else ("", "unknown")
        extra = []
        for p in d.get("extraParameters") or []:
            if isinstance(p, dict):
                extra.append({
                    "name": p.get("name"),
                    "gui_name": p.get("guiName"),
                    "default": p.get("default"),
                    "min": p.get("min"),
                    "max": p.get("max"),
                })
        short = d.get("shortName")
        ver = d.get("version")
        model_id = f"{short}-{ver}" if short and ver not in (None, "") else (short or "")
        models.append({
            "id": model_id,
            "short_name": short,
            "display_name": d.get("displayName"),
            "type": mtype,
            "kind": kind,
            "filter": filt,
            "version": d.get("version"),
            "enabled": bool(d.get("enabled", 1)),
            "noise_level": d.get("noiseLevel"),
            "interlaced": bool(d.get("interlacedFrames")),
            "extra_parameters": extra,
            "file": f.name,
        })

    _model_cache = models
    return models


def models_by_kind(env: TopazEnv, kind: str | None = None) -> list[dict[str, Any]]:
    ms = load_models(env)
    ms = [m for m in ms if m["enabled"]]
    if kind:
        ms = [m for m in ms if m["kind"] == kind]
    return ms


def check_model(env: TopazEnv, name: str, expect_kind: str | None = None) -> dict[str, Any]:
    """校验模型短名是否存在、启停状态、类型是否匹配。"""
    if not name:
        raise TopazError("必须指定 model（用 `topaz-cli models` 查看可用短名）。")
    ms = load_models(env)
    hits = [m for m in ms if m["id"] == name]
    if not hits:
        # 允许只给家族名（如 "iris"）→ 取该家族最高版本
        hits = [m for m in ms if m["short_name"] == name.split("-")[0]]
        if hits:
            hits.sort(key=lambda m: (m["version"] or 0))
            hits = [hits[-1]]
    if not hits:
        near = sorted({m["id"] for m in ms if m["enabled"]})
        raise TopazError(f"未知模型 '{name}'。可用模型：{', '.join(near)}")
    m = hits[0]
    if not m["enabled"]:
        raise TopazError(f"模型 {name} 在当前版本被禁用（enabled=0），换一个或升级 Topaz。")
    if expect_kind and m["kind"] != expect_kind:
        raise TopazError(
            f"模型 {name} 属于 {m['kind']}（{m['filter']}），不能用于 {expect_kind}。"
        )
    return m


# --------------------------------------------------------------------------- #
# 媒体探测
# --------------------------------------------------------------------------- #

@dataclass
class MediaInfo:
    path: str
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration: float = 0.0
    frames: int = 0
    codec: str = ""
    pix_fmt: str = ""
    bitrate: int = 0
    has_audio: bool = False
    audio_codec: str = ""
    rotation: int = 0

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["resolution"] = self.resolution
        return d


def probe(env: TopazEnv, path: str | os.PathLike[str]) -> MediaInfo:
    p = Path(path)
    if not p.exists():
        raise TopazError(f"输入文件不存在：{p}")
    cmd = [str(env.ffprobe), "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(p)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120, env=env.child_env())
    if r.returncode != 0:
        raise TopazError(f"ffprobe 失败：{r.stderr.strip()[:400]}")
    d = json.loads(r.stdout or "{}")
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v:
        raise TopazError(f"{p} 没有视频流。")

    def _fps(s: dict[str, Any]) -> float:
        for key in ("r_frame_rate", "avg_frame_rate"):
            raw = s.get(key) or "0/1"
            try:
                n, dd = raw.split("/")
                if float(dd) != 0:
                    val = float(n) / float(dd)
                    if val > 0:
                        return round(val, 6)
            except Exception:
                continue
        return 0.0

    fmt = d.get("format", {})
    duration = float(fmt.get("duration") or v.get("duration") or 0)
    fps = _fps(v)
    frames = int(v.get("nb_frames") or 0) or (int(duration * fps) if duration and fps else 0)

    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                rot = int(float(sd["rotation"]))
            except Exception:
                pass

    return MediaInfo(
        path=str(p.resolve()),
        width=int(v.get("width") or 0),
        height=int(v.get("height") or 0),
        fps=fps,
        duration=round(duration, 3),
        frames=frames,
        codec=v.get("codec_name") or "",
        pix_fmt=v.get("pix_fmt") or "",
        bitrate=int(fmt.get("bit_rate") or v.get("bit_rate") or 0),
        has_audio=a is not None,
        audio_codec=(a or {}).get("codec_name") or "",
        rotation=rot,
    )


# --------------------------------------------------------------------------- #
# 滤镜构造
# --------------------------------------------------------------------------- #

def _num(v: Any) -> str:
    """ffmpeg 选项值格式化：整数不带小数点，浮点去掉尾零，字符串原样。"""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, (float,)):
        f = float(v)
    else:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return str(v)
    if f == int(f):
        return str(int(f))
    return f"{f:.6f}".rstrip("0").rstrip(".")


def _dict_str(params: dict[str, Any]) -> str:
    """把模型专属参数编成 ffmpeg 的 dictionary 形式。

    filtergraph 里键名不能含空格，所以统一转成蛇形；调用方应优先使用
    模型 json 中的内部名（如 add_noise / recover_details）。
    """
    parts = []
    for k, v in params.items():
        key = str(k).strip().lower().replace(" ", "_").replace(":", "_")
        parts.append(f"{key}={_num(v)}")
    return ":".join(parts)


def _merge_opts(opts: dict[str, Any], allowed: Sequence[str], filt: str) -> dict[str, Any]:
    unknown = [k for k in opts if k not in allowed]
    if unknown:
        raise TopazError(
            f"{filt} 不支持参数：{', '.join(unknown)}。支持：{', '.join(allowed)}"
        )
    return {k: v for k, v in opts.items() if v is not None}


MAX_UP_SCALE = 4   # tvai_up 单次最大放大倍数（实测：超过会被静默钳制到 4x）


def _emit_up(model: str, opts: dict[str, Any], params: dict[str, Any] | None,
             scale: int = 1, w: int = 0, h: int = 0) -> str:
    """拼一个 tvai_up 滤镜串。w/h 优先于 scale（两者互斥，w/h 时 scale 归 0）。"""
    body: dict[str, Any] = {"model": model}
    if w or h:
        body["scale"] = 0
        if w:
            body["w"] = int(w)
        if h:
            body["h"] = int(h)
    else:
        body["scale"] = int(scale)
    for k, v in opts.items():
        if v is not None:
            body[k] = v
    txt = ":".join(f"{k}={_num(v)}" for k, v in body.items())
    if params:
        txt += f":parameters={_dict_str(params)}"
    return f"tvai_up={txt}"


def build_up_filters(up: dict[str, Any], env: TopazEnv,
                     src_w: int, src_h: int) -> tuple[list[str], int, int, list[str]]:
    """返回 (滤镜串列表, 目标宽, 目标高, 备注)。

    tvai_up 单次最大 4x，且 w/h 只决定缩放比例（保持宽高比）。
    目标超过 4x 时自动拆成多过链式放大；目标宽高比与源不同时，
    末级补一个 ffmpeg scale 把画面拉到精确尺寸。
    """
    up = dict(up or {})
    model = up.pop("model", None) or "ahq-12"
    check_model(env, model, expect_kind="upscale")

    params = up.pop("parameters", None)
    w = int(up.get("w") or 0)
    h = int(up.get("h") or 0)
    scale = int(up.get("scale") or 0)
    base_opts = _merge_opts(
        {k: v for k, v in up.items() if k not in ("w", "h", "scale")}, UP_OPTS, "tvai_up")

    notes: list[str] = []
    # ---- 计算目标尺寸（保持宽高比推另一边） ----
    if w or h:
        if w and h:
            tw, th = w, h
        elif w:
            tw, th = w, max(1, round(src_h * w / src_w))
        else:
            th, tw = h, max(1, round(src_w * h / src_h))
    elif scale > 1:
        tw, th = src_w * scale, src_h * scale
    else:
        tw, th = src_w, src_h

    filters: list[str] = []
    cur_w, cur_h = src_w, src_h
    remaining = max(tw / src_w, th / src_h)

    # ---- 超过 4x 就分多过 ----
    passes = 0
    while remaining > MAX_UP_SCALE + 1e-9:
        filters.append(_emit_up(model, base_opts, params, scale=MAX_UP_SCALE))
        cur_w *= MAX_UP_SCALE
        cur_h *= MAX_UP_SCALE
        remaining /= MAX_UP_SCALE
        passes += 1

    # ---- 末过：精确打靶 ----
    if tw == src_w and th == src_h:
        filters.append(_emit_up(model, base_opts, params, scale=1))
    else:
        filters.append(_emit_up(model, base_opts, params, w=tw, h=th))

    if passes:
        notes.append(f"目标 {tw}x{th} 超过单次 4x 上限 → 自动分 {len(filters)} 过链式放大")

    # ---- tvai_up 保持宽高比：若与目标不一致，补 ffmpeg scale 拉回精确尺寸 ----
    if w and h:
        ratio = max(tw / cur_w, th / cur_h)
        fit_w, fit_h = round(cur_w * ratio), round(cur_h * ratio)
        if abs(fit_w - tw) > 1 or abs(fit_h - th) > 1:
            filters.append(f"scale={tw}:{th}:flags=lanczos")
            notes.append(
                f"目标宽高比与源不一致（tvai_up 保持宽高比会给 {fit_w}x{fit_h}），"
                f"末级用 ffmpeg scale 拉成 {tw}x{th}")

    notes.insert(0, f"超分：{model} → 目标 {tw}x{th}")
    return filters, tw, th, notes


def build_fi_filter(fi: dict[str, Any], env: TopazEnv, src_fps: float, dup: bool = True) -> str:
    """tvai_fi 滤镜串。fps 与 slowmo 至少给一个。"""
    fi = dict(fi or {})
    model = fi.pop("model", None) or "chr-2"
    check_model(env, model, expect_kind="interpolate")
    fi["model"] = model

    fps = fi.get("fps")
    slowmo = fi.get("slowmo")
    if not fps and not slowmo:
        raise TopazError(
            "帧插值需要 fps 或 slowmo 之一。"
            "例：--fps 60（提到 60fps）或 --slowmo 4（慢放 4 倍）。"
        )
    if not fps and slowmo and src_fps:
        # slowmo 而不给 fps 时，输出帧率应同步放大，否则时长会被改
        fi["fps"] = round(src_fps * float(slowmo), 6)
    if fps and not slowmo:
        fi["slowmo"] = 1
    if not dup:
        fi["rdt"] = -1

    params = fi.pop("parameters", None)
    opts = _merge_opts(fi, FI_OPTS, "tvai_fi")
    # fps 显式给值，避免 "Unable to parse option value 0 as video rate" 的噪声
    opts.pop("fps", None)
    body = ":".join(f"{k}={_num(v)}" for k, v in opts.items())
    if fps:
        body += f":fps={_num(fps)}"
    if params:
        body += f":parameters={_dict_str(params)}"
    return f"tvai_fi={body}"


def build_stb_filter(stb: dict[str, Any], env: TopazEnv) -> str:
    stb = dict(stb or {})
    model = stb.pop("model", None) or "ref-2"
    check_model(env, model, expect_kind="stabilize")
    stb["model"] = model
    params = stb.pop("parameters", None)
    opts = _merge_opts(stb, STB_OPTS, "tvai_stb")
    body = ":".join(f"{k}={_num(v)}" for k, v in opts.items())
    if params:
        body += f":parameters={_dict_str(params)}"
    return f"tvai_stb={body}"


def make_even(n: int | None, base: int | None = None, factor: int = 1) -> int | None:
    if n:
        return (int(n) // 2) * 2
    if base:
        return ((int(base) * factor) // 2) * 2
    return None


# --------------------------------------------------------------------------- #
# 任务规格
# --------------------------------------------------------------------------- #

@dataclass
class EncodeSpec:
    """输出编码。默认 NVENC HEVC（本机 RTX 可行，画质/体积比好）。"""

    codec: str = "hevc_nvenc"
    preset: str = "p5"
    cq: int | None = 20
    bitrate: str | None = None
    pix_fmt: str | None = None
    profile: str | None = None
    extra: list[str] = field(default_factory=list)
    audio: str = "copy"          # copy | aac | none
    audio_bitrate: str = "192k"
    faststart: bool = True
    tag_colors: bool = False

    def args(self) -> list[str]:
        c = self.codec.lower()
        if c in ("libx264", "libx265", "x264", "x265"):
            raise TopazError(SOFTWARE_H264_HINT)
        out: list[str] = ["-c:v", self.codec]
        if "nvenc" in c:
            out += ["-preset", self.preset]
            if self.bitrate:
                out += ["-b:v", self.bitrate]
            elif self.cq is not None:
                out += ["-rc", "vbr", "-cq", str(int(self.cq)), "-b:v", "0"]
        elif "qsv" in c:
            if self.bitrate:
                out += ["-b:v", self.bitrate]
            elif self.cq is not None:
                out += ["-global_quality", str(int(self.cq))]
        elif "amf" in c:
            if self.bitrate:
                out += ["-b:v", self.bitrate]
            elif self.cq is not None:
                out += ["-rc", "cqp", "-qp_i", str(int(self.cq)), "-qp_p", str(int(self.cq))]
        elif c in ("prores_ks", "prores", "prores_aw"):
            out += ["-profile:v", self.profile or "3"]
        else:
            if self.bitrate:
                out += ["-b:v", self.bitrate]
            if self.cq is not None and ("libvpx" in c or "libaom" in c):
                out += ["-crf", str(int(self.cq))]

        if self.pix_fmt:
            out += ["-pix_fmt", self.pix_fmt]
        out += self.extra

        if self.audio == "none":
            out += ["-an"]
        elif self.audio == "copy":
            out += ["-c:a", "copy"]
        else:
            out += ["-c:a", self.audio, "-b:a", self.audio_bitrate]

        if self.faststart:
            out += ["-movflags", "+faststart"]
        if self.tag_colors:
            out += ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
        return out


@dataclass
class Job:
    """一个可序列化、可复现、可干跑的任务。"""

    input: str
    output: str
    up: dict[str, Any] | None = None
    fi: dict[str, Any] | None = None
    stb: dict[str, Any] | None = None
    encode: dict[str, Any] = field(default_factory=lambda: asdict(EncodeSpec()))
    raw_vf: str | None = None       # 逃生口：追加任意 ffmpeg 滤镜
    order: str = "up,fi,stb"        # 滤镜顺序，可改
    overwrite: bool = True
    start: float | None = None      # 只处理片段
    end: float | None = None
    name: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Job":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Plan:
    """干跑结果：完整命令行 + 可读的解释。"""

    cmd: list[str]
    filter_chain: str
    info: MediaInfo
    out_w: int | None = None
    out_h: int | None = None
    out_fps: float | None = None
    notes: list[str] = field(default_factory=list)

    def shell(self) -> str:
        def q(s: str) -> str:
            return f'"{s}"' if (" " in s or "\t" in s) else s
        return " ".join(q(c) for c in self.cmd)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cmd": self.cmd,
            "shell": self.shell(),
            "filter_chain": self.filter_chain,
            "input": self.info.to_dict(),
            "out_width": self.out_w,
            "out_height": self.out_h,
            "out_fps": self.out_fps,
            "notes": self.notes,
        }


def build_plan(env: TopazEnv, job: Job) -> Plan:
    """把 Job 编译成 ffmpeg 命令行。不执行、不落盘。"""
    require_tvai(env)
    info = probe(env, job.input)
    if Path(job.input).resolve() == Path(job.output).resolve():
        raise TopazError("输入与输出是同一个文件，拒绝覆盖。")

    notes: list[str] = []
    parts: list[str] = []
    out_w, out_h = info.width, info.height
    out_fps = info.fps

    seq = [s.strip() for s in (job.order or "up,fi,stb").split(",") if s.strip()]
    for stage in seq:
        if stage == "up" and job.up:
            uf, uw, uh, un = build_up_filters(job.up, env, out_w, out_h)
            parts.extend(uf)
            out_w, out_h = uw, uh
            notes.extend(un)
        elif stage == "fi" and job.fi:
            parts.append(build_fi_filter(job.fi, env, info.fps))
            f_fps = job.fi.get("fps")
            f_slow = job.fi.get("slowmo") or 1
            if f_fps:
                out_fps = float(f_fps)
            elif info.fps:
                out_fps = round(info.fps * float(f_slow), 6)
            notes.append(f"插帧：{job.fi.get('model')} → {out_fps}fps")
        elif stage == "stb" and job.stb:
            parts.append(build_stb_filter(job.stb, env))
            notes.append(f"稳定：{job.stb.get('model') or 'ref-2'}")
        elif stage in ("up", "fi", "stb"):
            continue
        else:
            raise TopazError(f"未知处理阶段 '{stage}'，只支持 up / fi / stb。")

    if not parts:
        raise TopazError("任务里没有任何处理步骤（up / fi / stb 至少给一个）。")

    if job.raw_vf:
        parts.append(job.raw_vf.strip(" ,"))
        notes.append(f"追加自定义滤镜：{job.raw_vf}")

    # NVENC 要求 yuv420p 时宽高为偶数
    enc_spec = EncodeSpec(**{**asdict(EncodeSpec()), **(job.encode or {})})
    if out_w and out_h and (enc_spec.pix_fmt in (None, "yuv420p", "nv12")):
        ew, eh = make_even(out_w), make_even(out_h)
        if (ew, eh) != (out_w, out_h):
            parts.append(f"scale={ew}:{eh}:flags=lanczos")
            notes.append(f"宽高 {out_w}x{out_h} 含奇数，已校正为 {ew}x{eh}（yuv420p 要求）")
            out_w, out_h = ew, eh

    chain = ",".join(parts)
    if not Path(job.output).parent.exists():
        Path(job.output).parent.mkdir(parents=True, exist_ok=True)

    cmd: list[str] = [str(env.ffmpeg), "-hide_banner", "-nostdin"]
    cmd += ["-y"] if job.overwrite else ["-n"]
    if job.start is not None:
        cmd += ["-ss", _num(job.start)]
    cmd += ["-i", str(job.input)]
    if job.end is not None:
        cmd += ["-to", _num(job.end)]
    cmd += ["-map", "0:v:0"]
    if info.has_audio:
        cmd += ["-map", "0:a?"]
    cmd += ["-vf", chain]
    cmd += enc_spec.args()
    cmd += ["-progress", "pipe:1", "-nostats", str(job.output)]

    return Plan(cmd=cmd, filter_chain=chain, info=info,
                out_w=out_w, out_h=out_h, out_fps=out_fps, notes=notes)


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #

@dataclass
class RunResult:
    ok: bool
    job: dict[str, Any]
    plan: dict[str, Any]
    elapsed: float
    returncode: int
    output_info: dict[str, Any] | None = None
    error: str = ""
    log_tail: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_progress(line: str, state: dict[str, Any]) -> None:
    if "=" not in line:
        return
    k, _, v = line.partition("=")
    k, v = k.strip(), v.strip()
    if k in ("frame", "fps", "speed", "total_size", "bitrate"):
        state[k] = v
    elif k == "out_time_us" and v.isdigit():
        state["out_time_s"] = int(v) / 1_000_000
    elif k == "out_time_ms" and v.isdigit():
        state["out_time_s"] = int(v) / 1_000_000
    elif k == "progress":
        state["progress"] = v


def run_plan(env: TopazEnv, plan: Plan, job: Job | None = None,
             on_progress: Callable[[dict[str, Any]], None] | None = None,
             timeout: float | None = None,
             cancel_event: "threading.Event | None" = None) -> RunResult:
    """执行 Plan，解析 -progress 输出，返回结构化结果。

    cancel_event 被 set 时终止子进程，返回 ok=False 且 error 标注为取消。
    """
    t0 = time.time()
    total = plan.info.frames or 0
    state: dict[str, Any] = {"frame": "0", "progress": "continue"}
    stderr_lines: list[str] = []
    lock = threading.Lock()

    proc = subprocess.Popen(
        plan.cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env.child_env(),
    )

    def read_out() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            _parse_progress(raw, state)
            if on_progress:
                snap = dict(state)
                if total:
                    try:
                        snap["percent"] = round(min(100.0, int(state["frame"]) / total * 100), 1)
                    except Exception:
                        pass
                if plan.info.duration and state.get("out_time_s") is not None:
                    snap["elapsed_ratio"] = round(min(1.0, state["out_time_s"] / plan.info.duration), 4)
                try:
                    on_progress(snap)
                except Exception:
                    pass

    def read_err() -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            with lock:
                stderr_lines.append(raw.rstrip("\n"))
                if len(stderr_lines) > 4000:
                    del stderr_lines[:2000]

    t_out = threading.Thread(target=read_out, daemon=True)
    t_err = threading.Thread(target=read_err, daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    cancelled = False
    try:
        deadline = (time.time() + timeout) if timeout else None
        while True:
            if proc.poll() is not None:
                break
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.kill()
                proc.wait()
                break
            if deadline and time.time() > deadline:
                timed_out = True
                proc.kill()
                proc.wait()
                break
            time.sleep(0.2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    t_out.join(timeout=5)
    t_err.join(timeout=5)

    elapsed = time.time() - t0
    rc = proc.returncode
    err_text = ""
    if cancelled:
        err_text = "已取消（cancel_event 触发）。"
    elif rc != 0:
        noise = re.compile(r"No accelerated colorspace|deprecated pixel format|swscaler", re.I)
        keep = [ln for ln in stderr_lines if ln.strip() and not noise.search(ln)]
        err_text = "\n".join(keep[-25:]) or "未知错误"
        if timed_out:
            err_text = f"超时被终止（{timeout}s）。\n" + err_text

    out_info: dict[str, Any] | None = None
    target = job.output if job else plan.cmd[-1]
    if rc == 0 and not cancelled and Path(target).exists():
        try:
            out_info = probe(env, target).to_dict()
        except Exception:
            out_info = None

    with lock:
        tail = stderr_lines[-25:]

    return RunResult(
        ok=(rc == 0 and not timed_out and not cancelled),
        job=job.to_dict() if job else {},
        plan=plan.to_dict(),
        elapsed=round(elapsed, 2),
        returncode=rc,
        output_info=out_info,
        error=err_text,
        log_tail=tail,
    )


# --------------------------------------------------------------------------- #
# 批处理队列
# --------------------------------------------------------------------------- #

@dataclass
class QueueState:
    """批处理状态文件：支持失败重试与断点续跑。"""

    path: Path
    jobs: list[dict[str, Any]] = field(default_factory=list)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load_or_create(cls, path: str | os.PathLike[str], jobs: list[Job]) -> "QueueState":
        p = Path(path)
        if p.exists():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                return cls(path=p, jobs=d.get("jobs", []), results=d.get("results", {}))
            except Exception:
                pass
        return cls(path=p, jobs=[j.to_dict() for j in jobs], results={})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(
            {"jobs": self.jobs, "results": self.results},
            ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def pending(self, retry_failed: bool = True) -> list[dict[str, Any]]:
        out = []
        for j in self.jobs:
            key = j["output"]
            r = self.results.get(key)
            if r and r.get("ok"):
                continue
            if r and not r.get("ok") and not retry_failed:
                continue
            out.append(j)
        return out


def run_queue(env: TopazEnv, queue: QueueState, retry_failed: bool = True,
              stop_on_error: bool = False,
              on_event: Callable[[str, dict[str, Any]], None] | None = None) -> dict[str, Any]:
    todo = queue.pending(retry_failed=retry_failed)
    done = failed = skipped = 0

    for idx, jd in enumerate(todo, 1):
        job = Job.from_dict(jd)
        key = job.output

        def emit(kind: str, payload: dict[str, Any]) -> None:
            if on_event:
                try:
                    on_event(kind, payload)
                except Exception:
                    pass

        emit("job_start", {"index": idx, "total": len(todo), "job": jd})
        try:
            plan = build_plan(env, job)
            res = run_plan(env, plan, job, on_progress=lambda s: emit("progress", {"index": idx, "job": jd, **s}))
        except TopazError as e:
            res = RunResult(ok=False, job=jd, plan={}, elapsed=0.0, returncode=-1, error=str(e))

        queue.results[key] = res.to_dict()
        queue.save()
        if res.ok:
            done += 1
            emit("job_done", {"index": idx, "job": jd, "result": res.to_dict()})
        else:
            failed += 1
            emit("job_failed", {"index": idx, "job": jd, "error": res.error})
            if stop_on_error:
                break

    return {"total_planned": len(todo), "done": done, "failed": failed,
            "skipped": skipped, "state_file": str(queue.path)}


# --------------------------------------------------------------------------- #
# 便捷构造
# --------------------------------------------------------------------------- #

def find_videos(path: str | os.PathLike[str],
                exts: Sequence[str] = (".mp4", ".mov", ".mkv", ".avi", ".m4v",
                                       ".wmv", ".flv", ".webm", ".mts", ".m2ts", ".ts"),
                recursive: bool = True) -> list[Path]:
    p = Path(path)
    if p.is_file():
        return [p]
    pat = "**/*" if recursive else "*"
    return sorted([f for f in p.glob(pat) if f.is_file() and f.suffix.lower() in exts])


def guess_output(src: Path, out_dir: Path | None, suffix: str = "_topaz",
                 ext: str | None = None, container: str = ".mp4") -> Path:
    name = f"{src.stem}{suffix}{ext or container}"
    base = Path(out_dir) if out_dir else src.parent
    return base / name


def encode_for_codec(codec: str) -> dict[str, Any]:
    """按编码器给出合理的默认参数组合。"""
    c = codec.lower()
    spec = asdict(EncodeSpec())
    spec["codec"] = codec
    if "nvenc" in c:
        spec["preset"], spec["cq"], spec["bitrate"] = "p5", 20, None
    elif "qsv" in c:
        spec["preset"], spec["cq"], spec["bitrate"] = "medium", 22, None
    elif "amf" in c:
        spec["preset"], spec["cq"], spec["bitrate"] = "balanced", 22, None
    elif c in ("prores_ks", "prores", "prores_aw"):
        spec["preset"], spec["cq"], spec["bitrate"] = None, None, None
        spec["profile"] = "3"
        spec["audio"] = "aac"
    elif "libvpx" in c or "libaom" in c:
        spec["preset"], spec["cq"], spec["bitrate"] = None, 30, None
        spec["audio"] = "libopus"
    return spec


__all__ = [
    "TopazEnv", "TopazError", "MediaInfo", "EncodeSpec", "Job", "Plan", "RunResult",
    "QueueState", "discover", "probe", "load_models", "models_by_kind", "check_model",
    "build_up_filters", "build_fi_filter", "build_stb_filter", "build_plan",
    "run_plan", "run_queue", "find_videos", "guess_output", "encode_for_codec",
    "UP_OPTS", "FI_OPTS", "STB_OPTS", "MODEL_TYPES", "make_even", "MAX_UP_SCALE",
]