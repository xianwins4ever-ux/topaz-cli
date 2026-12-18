#!/usr/bin/env python
"""topaz-cli — Topaz Video AI 的命令行自动化封装。

用法示例
--------
  topaz-cli doctor
  topaz-cli models --kind upscale
  topaz-cli probe in.mp4
  topaz-cli plan in.mp4 -o out.mp4 --model iris-3 --scale 2 --noise 0.15 --blend 0.1
  topaz-cli up in.mp4 -o out.mp4 --model prob-4 --w 3840 --h 2160 --blend 0.12
  topaz-cli fi in.mp4 -o out60.mp4 --fps 60
  topaz-cli enhance in.mp4 --out-dir ./out --model iris-3 --scale 2 --fps 60
  topaz-cli batch ./clips --out-dir ./out --model iris-3 --scale 2 --fps 60
  topaz-cli resume ./out/.topaz-state.json

设计：本工具只拼命令行并调度，推理全部交给 Topaz 自带 ffmpeg。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

# Windows 控制台默认 cp936，中文会乱码；强制 UTF-8
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))

import topaz_engine as te


# --------------------------------------------------------------------------- #
# 输出小工具
# --------------------------------------------------------------------------- #

def eprint(*a: Any, **kw: Any) -> None:
    print(*a, file=sys.stderr, **kw)


def human_size(n: int | float | None) -> str:
    if not n:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def human_time(sec: float | None) -> str:
    if not sec:
        return "-"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def kv_table(rows: list[tuple[str, Any]], indent: int = 2) -> str:
    if not rows:
        return ""
    w = max(len(str(k)) for k, _ in rows)
    pad = " " * indent
    return "\n".join(f"{pad}{str(k).ljust(w)}  {v}" for k, v in rows)


class Progress:
    """终端单行进度。--json 或非 tty 时静默。"""

    def __init__(self, enabled: bool = True, total_frames: int = 0, duration: float = 0.0):
        self.enabled = enabled
        self.total = total_frames
        self.duration = duration
        self.t0 = time.time()
        self.last = 0.0

    def __call__(self, s: dict[str, Any]) -> None:
        if not self.enabled:
            return
        now = time.time()
        if now - self.last < 0.25 and s.get("progress") != "end":
            return
        self.last = now

        frame = s.get("frame", "?")
        pct = s.get("percent")
        speed = s.get("speed", "")
        try:
            sp = float(str(speed).rstrip("x"))
        except Exception:
            sp = 0.0

        eta = ""
        if sp > 0 and self.total and str(frame).isdigit():
            remain = (self.total - int(frame)) / max(sp * 1.0, 1e-6)
            eta = f" ETA {human_time(remain)}"

        bar = ""
        if pct is not None:
            filled = int(pct / 100 * 24)
            bar = "[" + "#" * filled + "." * (24 - filled) + f"] {pct:5.1f}%"
        sys.stderr.write(f"\r  {bar} frame {frame}{'/' + str(self.total) if self.total else ''}"
                         f" {speed}{eta}   ")
        sys.stderr.flush()
        if s.get("progress") == "end":
            sys.stderr.write("\n")


# --------------------------------------------------------------------------- #
# 参数组
# --------------------------------------------------------------------------- #

def add_env_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("环境")
    g.add_argument("--app-dir", help="Topaz Video AI 安装目录（默认自动探测）")
    g.add_argument("--models-dir", help="模型定义目录（默认自动探测）")


def add_up_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("超分 tvai_up（全部 AVOption）")
    g.add_argument("--model", "-m", default=None, help="模型短名，如 iris-3 / prob-4 / ahq-12")
    g.add_argument("--scale", "-s", type=int, default=None, help="放大倍数 0-4（用 --w/--h 时自动归 0）")
    g.add_argument("--w", "--width", dest="w", type=int, default=None, help="精确输出宽度")
    g.add_argument("--h", "--height", dest="h", type=int, default=None, help="精确输出高度")
    g.add_argument("--device", default=None, help="设备：-2 自动 / -1 CPU / 0,1.. 或 '0.1.3'")
    g.add_argument("--instances", type=int, default=None, help="额外模型实例 0-3")
    g.add_argument("--vram", type=float, default=None, help="显存上限比例 0.1-1")
    g.add_argument("--estimate", type=int, default=0,
                   help="自动参数估测帧数，0=关闭（默认关闭，保证手调参数不被覆盖）")
    g.add_argument("--preblur", type=float, default=None, help="抗锯齿/去模糊 -1..1")
    g.add_argument("--noise", type=float, default=None, help="去 ISO 噪点 -1..1")
    g.add_argument("--details", type=float, default=None, help="恢复细节 -1..1")
    g.add_argument("--halo", type=float, default=None, help="去锐化白边 -1..1")
    g.add_argument("--blur", type=float, default=None, help="额外锐化 -1..1")
    g.add_argument("--compression", type=float, default=None, help="去压缩伪影 -1..1")
    g.add_argument("--prenoise", type=float, default=None, help="输入前加噪 0..0.1")
    g.add_argument("--grain", type=float, default=None, help="输出加颗粒 0..0.1")
    g.add_argument("--gsize", type=float, default=None, help="颗粒尺寸 0..5")
    g.add_argument("--kcolor", type=int, default=None, help="模型要求时做额外校色 0/1")
    g.add_argument("--blend", type=float, default=None, help="与原始画面混合 0..1（防塑料感）")
    g.add_argument("--download", type=int, default=None, help="允许下载模型 0/1")
    g.add_argument("--param", "-p", action="append", default=[], metavar="KEY=VAL",
                   help="模型专属参数，可多次，如 -p add_noise=0.03 -p recover_details=0.5")


def add_fi_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("插帧 tvai_fi")
    g.add_argument("--fi-model", default=None, help="插帧模型，如 chr-2 / apo-8 / aion-1")
    g.add_argument("--fps", type=float, default=None, help="目标帧率，如 60")
    g.add_argument("--slowmo", type=float, default=None, help="慢放倍数 0.1-16")
    g.add_argument("--rdt", type=float, default=None, help="重复帧剔除阈值 -0.01..0.2")
    g.add_argument("--fi-device", default=None, help="插帧设备")
    g.add_argument("--fi-param", action="append", default=[], metavar="KEY=VAL",
                   help="插帧模型专属参数")


def add_stb_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("稳定 tvai_stb")
    g.add_argument("--stb-model", default=None, help="稳定模型，默认 ref-2")
    g.add_argument("--stb-full", type=int, default=None, help="1=全画幅合成 / 0=自动裁切")
    g.add_argument("--stb-smoothness", type=float, default=None, help="轨迹平滑 0-16")
    g.add_argument("--stb-dof", type=int, default=None, help="四位数开关：旋转/水平/垂直/缩放，如 1111")
    g.add_argument("--stb-roll", type=int, default=None, help="卷帘快门校正 0/1")
    g.add_argument("--stb-reduce", type=int, default=None, help="抖动抑制 0-5")
    g.add_argument("--stb-cs", type=float, default=None, help="画布放大倍数 1-8（同时设 csx/csy）")
    g.add_argument("--stb-cache", type=int, default=None, help="内存缓存 0-256")


def add_encode_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("编码输出")
    g.add_argument("--codec", default="hevc_nvenc",
                   help="视频编码器，默认 hevc_nvenc。无 libx264！可选 hevc_nvenc/h264_nvenc/"
                        "hevc_qsv/h264_qsv/hevc_amf/prores_ks/libvpx-vp9/libaom-av1")
    g.add_argument("--preset", default=None, help="编码 preset（nvenc: p1..p7）")
    g.add_argument("--cq", type=int, default=None, help="恒定质量（nvenc cq / qsv global_quality / crf）")
    g.add_argument("--bitrate", default=None, help="目标码率，如 20M（给了就忽略 cq）")
    g.add_argument("--pix-fmt", default=None, help="像素格式，默认 yuv420p")
    g.add_argument("--profile", default=None, help="prores 档位 0-5")
    g.add_argument("--audio", default="copy", help="copy / aac / none / 其他编码器名")
    g.add_argument("--audio-bitrate", default="192k")
    g.add_argument("--extra-arg", action="append", default=[], metavar="ARG",
                   help="追加任意 ffmpeg 输出参数，可多次（如 --extra-arg=-tag:v --extra-arg=hvc1）")
    g.add_argument("--tag-colors", action="store_true", help="强制写 bt709 色彩标记")


def add_io_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("输入输出")
    g.add_argument("input", help="输入文件或目录")
    g.add_argument("-o", "--output", help="输出文件（单文件模式）")
    g.add_argument("--out-dir", help="输出目录（批量模式）")
    g.add_argument("--suffix", default="_topaz", help="批量输出文件名后缀，默认 _topaz")
    g.add_argument("--container", default=".mp4", help="批量输出容器，默认 .mp4")
    g.add_argument("--start", type=float, default=None, help="只处理片段：起点秒")
    g.add_argument("--end", type=float, default=None, help="只处理片段：终点秒")
    g.add_argument("--raw-vf", default=None, help="追加任意 ffmpeg 滤镜串（逃生口）")
    g.add_argument("--order", default="up,fi,stb", help="滤镜顺序，默认 up,fi,stb")


def add_run_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("执行控制")
    g.add_argument("--dry-run", action="store_true", help="只打印命令行，不执行")
    g.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    g.add_argument("--progress", dest="progress", action="store_true", default=True)
    g.add_argument("--no-progress", dest="progress", action="store_false")
    g.add_argument("--state", help="批处理状态文件（默认 <out-dir>/.topaz-state.json）")
    g.add_argument("--retry", action="store_true", default=True, help="重跑上次失败的（默认开）")
    g.add_argument("--no-retry", dest="retry", action="store_false")
    g.add_argument("--stop-on-error", action="store_true")
    g.add_argument("--recursive", action="store_true", default=True)
    g.add_argument("--no-recursive", dest="recursive", action="store_false")


# --------------------------------------------------------------------------- #
# 参数 → Job
# --------------------------------------------------------------------------- #

def _pairs(items: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for it in items:
        if "=" not in it:
            raise SystemExit(f"--param 需要 KEY=VAL 形式，收到：{it}")
        k, _, v = it.partition("=")
        try:
            out[k.strip()] = float(v) if "." in v or "e" in v.lower() else int(v)
        except ValueError:
            out[k.strip()] = v.strip()
    return out


def build_job_from_args(a: argparse.Namespace, job_input: Path, job_output: Path) -> te.Job:
    up = None
    has_up = any([
        a.model, a.scale, a.w, a.h, a.noise is not None, a.details is not None,
        a.blend is not None, a.grain is not None, a.preblur is not None,
        a.halo is not None, a.blur is not None, a.compression is not None,
        a.prenoise is not None, a.gsize is not None, a.estimate, a.param,
    ])
    if has_up or (not a.fps and not a.slowmo and not a.stb_model):
        up = {
            "model": a.model or "ahq-12",
            "scale": a.scale, "w": a.w, "h": a.h,
            "device": a.device, "instances": a.instances, "vram": a.vram,
            "estimate": a.estimate,
            "preblur": a.preblur, "noise": a.noise, "details": a.details,
            "halo": a.halo, "blur": a.blur, "compression": a.compression,
            "prenoise": a.prenoise, "grain": a.grain, "gsize": a.gsize,
            "kcolor": a.kcolor, "download": a.download,
            "parameters": _pairs(a.param) or None,
        }
        if a.scale is None and not a.w and not a.h:
            up["scale"] = 2 if a.model else 1

    fi = None
    if a.fps or a.slowmo or a.fi_model:
        fi = {
            "model": a.fi_model or "chr-2",
            "fps": a.fps, "slowmo": a.slowmo, "rdt": a.rdt,
            "device": a.fi_device or a.device,
            "parameters": _pairs(a.fi_param) or None,
        }

    stb = None
    if a.stb_model or a.stb_smoothness is not None or a.stb_dof is not None:
        stb = {
            "model": a.stb_model or "ref-2",
            "full": a.stb_full, "smoothness": a.stb_smoothness,
            "dof": a.stb_dof, "roll": a.stb_roll, "reduce": a.stb_reduce,
            "cache": a.stb_cache,
            "csx": a.stb_cs, "csy": a.stb_cs,
            "device": a.device,
        }

    enc = te.encode_for_codec(a.codec)
    if a.preset:
        enc["preset"] = a.preset
    if a.cq is not None:
        enc["cq"] = a.cq
    if a.bitrate:
        enc["bitrate"] = a.bitrate
    if a.pix_fmt:
        enc["pix_fmt"] = a.pix_fmt
    if a.profile:
        enc["profile"] = a.profile
    enc["audio"] = a.audio
    enc["audio_bitrate"] = a.audio_bitrate
    enc["extra"] = list(a.extra_arg)
    enc["tag_colors"] = bool(a.tag_colors)

    return te.Job(
        input=str(job_input.resolve()),
        output=str(job_output.resolve()),
        up=up, fi=fi, stb=stb, encode=enc,
        raw_vf=a.raw_vf, order=a.order,
        start=a.start, end=a.end,
        name=job_input.stem,
    )


def cleanup_job(job: te.Job) -> te.Job:
    """去掉 None，保证存档干净可读。"""
    def slim(d: dict[str, Any] | None) -> dict[str, Any] | None:
        if not d:
            return None
        out = {k: v for k, v in d.items() if v is not None}
        return out or None
    job.up, job.fi, job.stb = slim(job.up), slim(job.fi), slim(job.stb)
    job.encode = {k: v for k, v in job.encode.items() if v not in (None, [], {})}
    return job


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #

def cmd_doctor(a: argparse.Namespace) -> int:
    rows: list[tuple[str, Any]] = []
    try:
        env = te.discover(a.app_dir, a.models_dir)
    except te.TopazError as e:
        eprint(f"[x] {e}")
        return 2

    rows.append(("安装目录", env.app_dir))
    rows.append(("ffmpeg", env.ffmpeg))
    rows.append(("ffprobe", env.ffprobe))
    rows.append(("ffmpeg 版本", env.ffmpeg_version or "?"))
    rows.append(("模型目录", env.models_dir or "未找到"))
    rows.append(("tvai 滤镜", ", ".join(env.filters) or "无"))

    ok = True
    try:
        te.require_tvai(env)
        rows.append(("滤镜自检", "通过"))
    except te.TopazError as e:
        rows.append(("滤镜自检", f"失败：{e}"))
        ok = False

    try:
        ms = te.load_models(env)
        kinds: dict[str, int] = {}
        for m in ms:
            if m["enabled"]:
                kinds[m["kind"]] = kinds.get(m["kind"], 0) + 1
        rows.append(("可用模型", ", ".join(f"{k}:{v}" for k, v in sorted(kinds.items()))))
    except te.TopazError as e:
        rows.append(("可用模型", f"失败：{e}"))
        ok = False

    # 编码器
    try:
        import subprocess
        out = subprocess.run([str(env.ffmpeg), "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=30,
                             env=env.child_env()).stdout
        wanted = ["hevc_nvenc", "h264_nvenc", "hevc_qsv", "hevc_amf", "prores_ks", "libvpx-vp9"]
        have = [w for w in wanted if w in out]
        rows.append(("编码器", ", ".join(have) or "无"))
        rows.append(("libx264", "有" if "libx264" in out else "无（正常：Topaz 版未编译）"))
    except Exception:
        pass

    if a.json:
        print(json.dumps({"ok": ok, "env": env.to_dict()}, ensure_ascii=False, indent=2))
    else:
        print("Topaz Video AI 环境自检")
        print(kv_table(rows))
        print()
        print("结论：" + ("一切就绪，可以开始处理。" if ok else "有问题，见上面失败项。"))
    return 0 if ok else 2


def cmd_models(a: argparse.Namespace) -> int:
    env = te.discover(a.app_dir, a.models_dir)
    ms = te.models_by_kind(env, a.kind)
    if a.json:
        print(json.dumps(ms, ensure_ascii=False, indent=2))
        return 0
    if not ms:
        print(f"（没有 kind={a.kind} 的可用模型）")
        return 0
    cur = None
    for m in ms:
        if m["kind"] != cur:
            cur = m["kind"]
            filt = m["filter"]
            print(f"\n== {cur}  ({filt}) ==")
        extra = ""
        if m["extra_parameters"]:
            extra = "  参数: " + ", ".join(
                f"{p['name']}({p['min']}~{p['max']},默认{p['default']})" for p in m["extra_parameters"])
        print(f"  {m['id']:<12} {m['display_name'] or '':<22} {extra}")
    print(f"\n共 {len(ms)} 个可用模型。用 --model <短名> 指定。")
    return 0


def cmd_probe(a: argparse.Namespace) -> int:
    env = te.discover(a.app_dir, a.models_dir)
    info = te.probe(env, a.input)
    if a.json:
        print(json.dumps(info.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(kv_table([
        ("文件", info.path),
        ("分辨率", f"{info.width}x{info.height}" + (f" (rotation {info.rotation})" if info.rotation else "")),
        ("帧率", info.fps),
        ("时长", f"{info.duration}s  ({human_time(info.duration)})"),
        ("帧数", info.frames),
        ("视频编码", f"{info.codec} / {info.pix_fmt}"),
        ("码率", human_size(info.bitrate and info.bitrate / 8) + "/s"),
        ("音频", f"{info.audio_codec}" if info.has_audio else "无"),
    ]))
    return 0


def _single(a: argparse.Namespace) -> int:
    env = te.discover(a.app_dir, a.models_dir)
    src = Path(a.input).expanduser()
    if not src.exists():
        eprint(f"[x] 输入不存在：{src}")
        return 2
    if a.output:
        dst = Path(a.output).expanduser()
    else:
        dst = te.guess_output(src, Path(a.out_dir) if a.out_dir else None,
                              a.suffix, container=a.container)

    job = cleanup_job(build_job_from_args(a, src, dst))
    try:
        plan = te.build_plan(env, job)
    except te.TopazError as e:
        eprint(f"[x] {e}")
        return 2

    if a.json:
        print(json.dumps({"job": job.to_dict(), "plan": plan.to_dict()},
                         ensure_ascii=False, indent=2))
        return 0

    print("── 命令预览 " + "─" * 50)
    print(plan.shell())
    print("── 说明 " + "─" * 54)
    for n in plan.notes:
        print("  · " + n)
    print(f"  · 输入 {plan.info.width}x{plan.info.height}@{plan.info.fps} "
          f"→ 输出 {plan.out_w}x{plan.out_h}@{plan.out_fps}")
    print()

    if a.dry_run:
        print("（--dry-run：不执行）")
        return 0

    prog = Progress(a.progress and sys.stderr.isatty(), plan.info.frames, plan.info.duration)
    res = te.run_plan(env, plan, job, on_progress=prog)
    if not a.progress or not sys.stderr.isatty():
        print(f"\r  完成，用时 {res.elapsed}s" + " " * 40)

    if res.ok:
        oi = res.output_info or {}
        print(f"✓ 输出 {job.output}")
        if oi:
            print(f"  {oi.get('width')}x{oi.get('height')} @ {oi.get('fps')}fps  "
                  f"{oi.get('codec')}  {human_time(oi.get('duration'))}")
    else:
        print(f"✗ 失败（rc={res.returncode}）")
        print(res.error)
        return 1
    return 0


def cmd_run_job(a: argparse.Namespace) -> int:
    env = te.discover(a.app_dir, a.models_dir)
    d = json.loads(Path(a.job_file).read_text(encoding="utf-8"))
    job = te.Job.from_dict(d)
    plan = te.build_plan(env, job)
    if a.json:
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(plan.shell())
    if a.dry_run:
        return 0
    res = te.run_plan(env, plan, job, on_progress=Progress(a.progress and sys.stderr.isatty(),
                                                           plan.info.frames, plan.info.duration))
    if a.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(("✓ " if res.ok else "✗ ") + job.output)
        if not res.ok:
            print(res.error)
    return 0 if res.ok else 1


def cmd_batch(a: argparse.Namespace) -> int:
    env = te.discover(a.app_dir, a.models_dir)
    files = te.find_videos(a.input, recursive=a.recursive)
    if not files:
        eprint(f"[x] {a.input} 下没有找到视频文件。")
        return 2

    out_dir = Path(a.out_dir or (Path(a.input).parent / "topaz_out"))
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = Path(a.state) if a.state else out_dir / ".topaz-state.json"

    jobs: list[te.Job] = []
    for f in files:
        dst = te.guess_output(f, out_dir, a.suffix, container=a.container)
        jobs.append(cleanup_job(build_job_from_args(a, f, dst)))

    queue = te.QueueState.load_or_create(state_path, jobs)
    if not queue.jobs:
        queue.jobs = [j.to_dict() for j in jobs]

    todo = queue.pending(retry_failed=a.retry)
    print(f"共 {len(files)} 个文件，待处理 {len(todo)} 个（已完成 {len(files) - len(todo)} 跳过）")
    print(f"状态文件：{state_path}")
    print()

    if not todo:
        print("全部已完成。")
        return 0

    if a.dry_run:
        for i, jd in enumerate(todo, 1):
            j = te.Job.from_dict(jd)
            try:
                plan = te.build_plan(env, j)
                print(f"[{i}/{len(todo)}] {Path(j.input).name} → {Path(j.output).name}")
                print("   " + plan.filter_chain)
            except te.TopazError as e:
                print(f"[{i}/{len(todo)}] {Path(j.input).name} ✗ {e}")
        return 0

    last_draw = [0.0]

    def on_event(kind: str, p: dict[str, Any]) -> None:
        idx, total = p.get("index"), p.get("total")
        if kind == "job_start":
            name = Path(p["job"]["input"]).name
            print(f"\n[{idx}/{total}] {name}")
        elif kind == "progress":
            now = time.time()
            if now - last_draw[0] < 0.3:
                return
            last_draw[0] = now
            frame = p.get("frame", "?")
            pct = p.get("percent")
            speed = p.get("speed", "")
            if pct is not None:
                filled = int(pct / 100 * 24)
                bar = "[" + "#" * filled + "." * (24 - filled) + f"] {pct:5.1f}%"
            else:
                bar = f"frame {frame}"
            sys.stderr.write(f"\r  {bar} frame {frame} {speed}      ")
            sys.stderr.flush()
        elif kind == "job_done":
            r = p.get("result", {})
            oi = r.get("output_info") or {}
            sys.stderr.write("\r" + " " * 70 + "\r")
            print(f"  ✓ {Path(p['job']['output']).name}  "
                  f"{oi.get('width')}x{oi.get('height')}  {r.get('elapsed')}s")
        elif kind == "job_failed":
            sys.stderr.write("\r" + " " * 70 + "\r")
            print(f"  ✗ {Path(p['job']['output']).name}\n    {p.get('error', '')[:300]}")

    summary = te.run_queue(env, queue, retry_failed=a.retry,
                           stop_on_error=a.stop_on_error, on_event=on_event)
    print()
    print(f"完成 {summary['done']} / 失败 {summary['failed']} / 计划 {summary['total_planned']}")
    if a.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["failed"] == 0 else 1


def cmd_resume(a: argparse.Namespace) -> int:
    env = te.discover(a.app_dir, a.models_dir)
    state_path = Path(a.state)
    if not state_path.exists():
        eprint(f"[x] 状态文件不存在：{state_path}")
        return 2
    d = json.loads(state_path.read_text(encoding="utf-8"))
    queue = te.QueueState(path=state_path, jobs=d.get("jobs", []), results=d.get("results", {}))
    todo = queue.pending(retry_failed=True)
    print(f"状态文件里有 {len(queue.jobs)} 个任务，待处理 {len(todo)} 个。")
    if not todo:
        print("全部已完成。")
        return 0
    if a.dry_run:
        for jd in todo:
            print("  ", Path(jd["input"]).name, "→", Path(jd["output"]).name)
        return 0
    summary = te.run_queue(env, queue, retry_failed=True,
                           stop_on_error=a.stop_on_error,
                           on_event=lambda k, p: print(
                               f"  [{p.get('index')}/{p.get('total')}] {k} "
                               f"{Path(p.get('job', {}).get('input', '')).name}"
                           ) if k in ("job_start", "job_done", "job_failed") else None)
    print(json.dumps(summary, ensure_ascii=False, indent=2) if a.json else
          f"\n完成 {summary['done']} / 失败 {summary['failed']}")
    return 0 if summary["failed"] == 0 else 1


def cmd_params(a: argparse.Namespace) -> int:
    """打印每个滤镜的完整参数表（含取值范围），方便查漏。"""
    tables = {
        "tvai_up": te.UP_OPTS, "tvai_fi": te.FI_OPTS,
        "tvai_stb": te.STB_OPTS, "tvai_pe": te.PE_OPTS, "tvai_cpe": te.CPE_OPTS,
    }
    if a.json:
        print(json.dumps(tables, ensure_ascii=False, indent=2))
        return 0
    for filt, opts in tables.items():
        print(f"\n== {filt} ==")
        for o in opts:
            print(f"  {o}")
    print("\n提示：模型专属参数用 --param add_noise=0.03 传入；范围见 `topaz-cli models`。")
    return 0


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="topaz-cli",
        description="Topaz Video AI 命令行封装：全参数、批量、可复现。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="先跑 `topaz-cli doctor` 检查环境；`topaz-cli models` 查模型短名。",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="环境自检")
    add_env_args(d)
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_doctor)

    m = sub.add_parser("models", help="列出可用模型")
    add_env_args(m)
    m.add_argument("--kind", choices=["upscale", "interpolate", "estimate", "pose", "stabilize"])
    m.add_argument("--json", action="store_true")
    m.set_defaults(func=cmd_models)

    pr = sub.add_parser("probe", help="读取媒体信息")
    add_env_args(pr)
    pr.add_argument("input")
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(func=cmd_probe)

    pa = sub.add_parser("params", help="列出各滤镜的全部参数名")
    pa.add_argument("--json", action="store_true")
    pa.set_defaults(func=cmd_params)

    for name, help_text in [
        ("up", "超分 / 增强（tvai_up）"),
        ("fi", "帧插值（tvai_fi）"),
        ("stb", "稳定（tvai_stb）"),
        ("enhance", "超分 + 插值 + 稳定 任意组合"),
        ("plan", "只生成命令，不执行"),
    ]:
        s = sub.add_parser(name, help=help_text)
        add_env_args(s)
        add_io_args(s)
        add_up_args(s)
        add_fi_args(s)
        add_stb_args(s)
        add_encode_args(s)
        add_run_args(s)
        if name == "plan":
            s.set_defaults(func=_single, dry_run=True)
        else:
            s.set_defaults(func=_single)

    b = sub.add_parser("batch", help="批量处理目录")
    add_env_args(b)
    add_io_args(b)
    add_up_args(b)
    add_fi_args(b)
    add_stb_args(b)
    add_encode_args(b)
    add_run_args(b)
    b.set_defaults(func=cmd_batch)

    r = sub.add_parser("run", help="执行 job JSON（可复现）")
    add_env_args(r)
    r.add_argument("job_file")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--json", action="store_true")
    r.add_argument("--progress", dest="progress", action="store_true", default=True)
    r.add_argument("--no-progress", dest="progress", action="store_false")
    r.set_defaults(func=cmd_run_job)

    rs = sub.add_parser("resume", help="从状态文件断点续跑")
    add_env_args(rs)
    rs.add_argument("state", help="状态文件路径")
    rs.add_argument("--dry-run", action="store_true")
    rs.add_argument("--json", action="store_true")
    rs.add_argument("--stop-on-error", action="store_true")
    rs.set_defaults(func=cmd_resume)

    return p


def main(argv: list[str] | None = None) -> int:
    p = build_parser()
    a = p.parse_args(argv)
    try:
        return int(a.func(a) or 0)
    except te.TopazError as e:
        eprint(f"[x] {e}")
        return 2
    except KeyboardInterrupt:
        eprint("\n已中断。状态文件保留，可用 resume 续跑。")
        return 130


if __name__ == "__main__":
    sys.exit(main())