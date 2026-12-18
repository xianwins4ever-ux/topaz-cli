#!/usr/bin/env python
"""topaz_mcp — Topaz Video AI 的 MCP server（stdio）。

与 topaz_cli.py 共用同一个 topaz_engine，不重复实现任何逻辑。

工具一览
--------
  topaz_doctor        环境自检
  topaz_probe         读媒体信息
  topaz_list_models   可用模型 + 专属参数范围
  topaz_plan          只生成命令不执行（先看再跑）
  topaz_enhance       超分 / 插值 / 稳定，全参数扁平接口
  topaz_run_spec      吃完整 job JSON（最灵活，可复现）
  topaz_run_async     后台跑，返回 job_id
  topaz_job_status    查进度 / 结果
  topaz_job_list      列全部任务
  topaz_job_cancel    取消
  topaz_batch         批量目录（后台队列 + 断点续跑）

启动：python topaz_mcp.py    （stdio 传输）
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))

import topaz_engine as te
from mcp.server.mcpserver import MCPServer


# --------------------------------------------------------------------------- #
# 服务与共享状态
# --------------------------------------------------------------------------- #

mcp = MCPServer(
    name="topaz",
    version="1.0.0",
    instructions=(
        "Topaz Video AI 本地自动化。推理全部交给 Topaz 自带 ffmpeg 的 tvai_up / tvai_fi / "
        "tvai_stb 滤镜。调用顺序建议：topaz_doctor → topaz_probe → topaz_plan（先看命令）→ "
        "topaz_enhance 或 topaz_run_async。长视频务必用 topaz_run_async，同步接口会阻塞。"
        "编码器没有 libx264，用 hevc_nvenc / h264_nvenc / hevc_qsv / prores_ks 等。"
    ),
)

_ENV: te.TopazEnv | None = None
_ENV_LOCK = threading.Lock()

JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()


def get_env() -> te.TopazEnv:
    global _ENV
    with _ENV_LOCK:
        if _ENV is None:
            _ENV = te.discover()
        return _ENV


def _err(e: Exception) -> dict[str, Any]:
    return {"ok": False, "error": str(e), "error_type": type(e).__name__}


def _job_view(jid: str) -> dict[str, Any]:
    j = JOBS.get(jid)
    if not j:
        return {"ok": False, "error": f"没有这个任务：{jid}"}
    return {
        "ok": True,
        "job_id": jid,
        "status": j["status"],
        "input": j["job"].get("input"),
        "output": j["job"].get("output"),
        "progress": j.get("progress"),
        "elapsed": round(time.time() - j["started"], 2),
        "result": j.get("result"),
        "error": j.get("error", ""),
    }


def _spawn(job: te.Job, label: str = "") -> str:
    """后台执行，返回 job_id。"""
    env = get_env()
    plan = te.build_plan(env, job)          # 先干跑：参数错在这里就抛，不进线程
    jid = uuid.uuid4().hex[:10]
    cancel = threading.Event()

    with JOBS_LOCK:
        JOBS[jid] = {
            "status": "running",
            "job": job.to_dict(),
            "plan": plan.to_dict(),
            "progress": {"frame": "0"},
            "started": time.time(),
            "result": None,
            "error": "",
            "cancel": cancel,
            "label": label or Path(job.input).name,
        }

    def on_progress(s: dict[str, Any]) -> None:
        with JOBS_LOCK:
            if jid in JOBS:
                JOBS[jid]["progress"] = s

    def worker() -> None:
        try:
            res = te.run_plan(env, plan, job, on_progress=on_progress, cancel_event=cancel)
            with JOBS_LOCK:
                JOBS[jid]["result"] = res.to_dict()
                JOBS[jid]["status"] = "done" if res.ok else ("cancelled" if cancel.is_set() else "failed")
                if not res.ok:
                    JOBS[jid]["error"] = res.error
        except Exception as e:  # noqa: BLE001
            with JOBS_LOCK:
                JOBS[jid]["status"] = "failed"
                JOBS[jid]["error"] = f"{type(e).__name__}: {e}"

    threading.Thread(target=worker, daemon=True, name=f"topaz-{jid}").start()
    return jid


# --------------------------------------------------------------------------- #
# 工具：诊断
# --------------------------------------------------------------------------- #

@mcp.tool(description="Topaz Video AI 环境自检：安装路径、ffmpeg 版本、tvai 滤镜、模型数量、可用编码器。")
def topaz_doctor() -> dict[str, Any]:
    try:
        env = get_env()
    except Exception as e:  # noqa: BLE001
        return _err(e)

    out: dict[str, Any] = {
        "ok": True,
        "env": env.to_dict(),
        "filters_ok": False,
        "models": {},
        "encoders": [],
        "libx264": False,
    }
    try:
        te.require_tvai(env)
        out["filters_ok"] = True
    except te.TopazError as e:
        out["ok"] = False
        out["filters_error"] = str(e)

    try:
        ms = te.load_models(env)
        kinds: dict[str, int] = {}
        for m in ms:
            if m["enabled"]:
                kinds[m["kind"]] = kinds.get(m["kind"], 0) + 1
        out["models"] = kinds
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["models_error"] = str(e)

    try:
        import subprocess
        txt = subprocess.run([str(env.ffmpeg), "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=30,
                             env=env.child_env()).stdout
        out["encoders"] = [e for e in
                           ("hevc_nvenc", "h264_nvenc", "hevc_qsv", "h264_qsv",
                            "hevc_amf", "h264_amf", "prores_ks", "libvpx-vp9", "libaom-av1")
                           if e in txt]
        out["libx264"] = "libx264" in txt
    except Exception:
        pass
    return out


@mcp.tool(description="读取视频媒体信息：分辨率、帧率、时长、帧数、编码、码率、有无音频。")
def topaz_probe(path: str) -> dict[str, Any]:
    try:
        info = te.probe(get_env(), path)
        return {"ok": True, **info.to_dict()}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(description="列出可用模型。kind: upscale(超分) / interpolate(插帧) / estimate / pose / stabilize。"
                     "返回模型 id、显示名、所属滤镜、以及模型专属参数的取值范围。")
def topaz_list_models(kind: str | None = None) -> dict[str, Any]:
    try:
        ms = te.models_by_kind(get_env(), kind)
        return {"ok": True, "count": len(ms),
                "models": [
                    {"id": m["id"], "name": m["display_name"], "kind": m["kind"],
                     "filter": m["filter"], "extra_parameters": m["extra_parameters"]}
                    for m in ms
                ]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(description="只生成 ffmpeg 命令行并返回，不执行。参数同 topaz_enhance。用于先确认再跑。")
def topaz_plan(
    input: str,
    output: str,
    up: dict[str, Any] | None = None,
    fi: dict[str, Any] | None = None,
    stb: dict[str, Any] | None = None,
    encode: dict[str, Any] | None = None,
    raw_vf: str | None = None,
    order: str = "up,fi,stb",
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    try:
        job = te.Job(input=input, output=output, up=up, fi=fi, stb=stb,
                     encode=encode or {}, raw_vf=raw_vf, order=order,
                     start=start, end=end)
        plan = te.build_plan(get_env(), job)
        return {"ok": True, "plan": plan.to_dict(), "job": job.to_dict()}
    except Exception as e:  # noqa: BLE001
        return _err(e)


# --------------------------------------------------------------------------- #
# 工具：执行（扁平全参数）
# --------------------------------------------------------------------------- #

@mcp.tool(description=(
    "同步执行超分/插值/稳定（短片段用；长视频请用 topaz_run_async）。"
    "超分参数：model/scale/w/h/device/instances/vram/estimate/preblur/noise/details/halo/blur/"
    "compression/prenoise/grain/gsize/kcolor/blend/params。"
    "插值：fi_model/fps/slowmo/rdt。稳定：stb_model/stb_full/stb_smoothness/stb_dof/"
    "stb_roll/stb_reduce。编码：codec/preset/cq/bitrate/pix_fmt/audio。"
    "params 是模型专属参数字典，如 {\"add_noise\":0.03,\"recover_details\":0.5}。"
))
def topaz_enhance(
    input: str,
    output: str,
    # ---- 超分 ----
    model: str | None = None,
    scale: int | None = None,
    w: int | None = None,
    h: int | None = None,
    device: str | None = None,
    instances: int | None = None,
    vram: float | None = None,
    estimate: int = 0,
    preblur: float | None = None,
    noise: float | None = None,
    details: float | None = None,
    halo: float | None = None,
    blur: float | None = None,
    compression: float | None = None,
    prenoise: float | None = None,
    grain: float | None = None,
    gsize: float | None = None,
    kcolor: int | None = None,
    blend: float | None = None,
    params: dict[str, Any] | None = None,
    # ---- 插值 ----
    fi_model: str | None = None,
    fps: float | None = None,
    slowmo: float | None = None,
    rdt: float | None = None,
    # ---- 稳定 ----
    stb_model: str | None = None,
    stb_full: int | None = None,
    stb_smoothness: float | None = None,
    stb_dof: int | None = None,
    stb_roll: int | None = None,
    stb_reduce: int | None = None,
    # ---- 编码 ----
    codec: str = "hevc_nvenc",
    preset: str | None = None,
    cq: int | None = None,
    bitrate: str | None = None,
    pix_fmt: str | None = None,
    audio: str = "copy",
    # ---- 其他 ----
    raw_vf: str | None = None,
    order: str = "up,fi,stb",
    start: float | None = None,
    end: float | None = None,
    dry_run: bool = False,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    try:
        up: dict[str, Any] | None = None
        if any(v is not None for v in
               (model, scale, w, h, noise, details, blend, grain, preblur, halo,
                blur, compression, prenoise, gsize, kcolor, instances, vram, params)):
            up = {
                "model": model, "scale": scale, "w": w, "h": h,
                "device": device, "instances": instances, "vram": vram,
                "estimate": estimate, "preblur": preblur, "noise": noise,
                "details": details, "halo": halo, "blur": blur,
                "compression": compression, "prenoise": prenoise,
                "grain": grain, "gsize": gsize, "kcolor": kcolor,
                "blend": blend, "parameters": params,
            }
            up = {k: v for k, v in up.items() if v is not None}

        fi: dict[str, Any] | None = None
        if fi_model or fps or slowmo:
            fi = {k: v for k, v in
                  {"model": fi_model or "chr-2", "fps": fps, "slowmo": slowmo,
                   "rdt": rdt, "device": device}.items() if v is not None}

        stb: dict[str, Any] | None = None
        if stb_model or stb_smoothness is not None or stb_dof is not None:
            stb = {k: v for k, v in
                   {"model": stb_model or "ref-2", "full": stb_full,
                    "smoothness": stb_smoothness, "dof": stb_dof,
                    "roll": stb_roll, "reduce": stb_reduce,
                    "device": device}.items() if v is not None}

        if not any([up, fi, stb, raw_vf]):
            return {"ok": False, "error": "至少要给一个处理步骤：超分(model/scale/w/h)、"
                                          "插值(fps/slowmo/fi_model)、稳定(stb_model) 或 raw_vf。"}

        enc = te.encode_for_codec(codec)
        if preset:
            enc["preset"] = preset
        if cq is not None:
            enc["cq"] = cq
        if bitrate:
            enc["bitrate"] = bitrate
        if pix_fmt:
            enc["pix_fmt"] = pix_fmt
        enc["audio"] = audio

        job = te.Job(input=input, output=output, up=up, fi=fi, stb=stb,
                     encode=enc, raw_vf=raw_vf, order=order, start=start, end=end)
        env = get_env()
        plan = te.build_plan(env, job)

        if dry_run:
            return {"ok": True, "dry_run": True, "plan": plan.to_dict()}

        res = te.run_plan(env, plan, job, timeout=timeout_s)
        return {"ok": res.ok, "result": res.to_dict()}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(description="用完整 job JSON 执行（可复现）。spec 结构见 topaz_plan 返回的 job 字段。")
def topaz_run_spec(spec: dict[str, Any], dry_run: bool = False,
                   timeout_s: float | None = None) -> dict[str, Any]:
    try:
        job = te.Job.from_dict(spec)
        env = get_env()
        plan = te.build_plan(env, job)
        if dry_run:
            return {"ok": True, "dry_run": True, "plan": plan.to_dict()}
        res = te.run_plan(env, plan, job, timeout=timeout_s)
        return {"ok": res.ok, "result": res.to_dict()}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(description="后台执行（立即返回 job_id）。参数完全同 topaz_enhance，长视频用这个。"
                     "之后用 topaz_job_status 查进度与结果。")
def topaz_run_async(
    input: str,
    output: str,
    model: str | None = None,
    scale: int | None = None,
    w: int | None = None,
    h: int | None = None,
    device: str | None = None,
    estimate: int = 0,
    preblur: float | None = None,
    noise: float | None = None,
    details: float | None = None,
    halo: float | None = None,
    blur: float | None = None,
    compression: float | None = None,
    prenoise: float | None = None,
    grain: float | None = None,
    gsize: float | None = None,
    kcolor: int | None = None,
    blend: float | None = None,
    params: dict[str, Any] | None = None,
    fi_model: str | None = None,
    fps: float | None = None,
    slowmo: float | None = None,
    rdt: float | None = None,
    stb_model: str | None = None,
    stb_smoothness: float | None = None,
    stb_dof: int | None = None,
    codec: str = "hevc_nvenc",
    preset: str | None = None,
    cq: int | None = None,
    bitrate: str | None = None,
    pix_fmt: str | None = None,
    audio: str = "copy",
    raw_vf: str | None = None,
    order: str = "up,fi,stb",
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    try:
        up: dict[str, Any] | None = None
        if any(v is not None for v in
               (model, scale, w, h, noise, details, blend, grain, preblur, halo,
                blur, compression, prenoise, gsize, kcolor, params)):
            up = {k: v for k, v in {
                "model": model, "scale": scale, "w": w, "h": h, "device": device,
                "estimate": estimate, "preblur": preblur, "noise": noise,
                "details": details, "halo": halo, "blur": blur,
                "compression": compression, "prenoise": prenoise,
                "grain": grain, "gsize": gsize, "kcolor": kcolor,
                "blend": blend, "parameters": params}.items() if v is not None}

        fi: dict[str, Any] | None = None
        if fi_model or fps or slowmo:
            fi = {k: v for k, v in {"model": fi_model or "chr-2", "fps": fps,
                                    "slowmo": slowmo, "rdt": rdt,
                                    "device": device}.items() if v is not None}

        stb: dict[str, Any] | None = None
        if stb_model or stb_smoothness is not None or stb_dof is not None:
            stb = {k: v for k, v in {"model": stb_model or "ref-2",
                                     "smoothness": stb_smoothness, "dof": stb_dof,
                                     "device": device}.items() if v is not None}

        if not any([up, fi, stb, raw_vf]):
            return {"ok": False, "error": "至少给一个处理步骤。"}

        enc = te.encode_for_codec(codec)
        for k, v in (("preset", preset), ("cq", cq), ("bitrate", bitrate), ("pix_fmt", pix_fmt)):
            if v is not None:
                enc[k] = v
        enc["audio"] = audio

        job = te.Job(input=input, output=output, up=up, fi=fi, stb=stb,
                     encode=enc, raw_vf=raw_vf, order=order, start=start, end=end)
        jid = _spawn(job)
        with JOBS_LOCK:
            plan_dict = JOBS[jid]["plan"]
        return {"ok": True, "job_id": jid, "status": "running",
                "filter_chain": plan_dict.get("filter_chain"),
                "poll_with": "topaz_job_status"}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool(description="查后台任务状态：status(running/done/failed/cancelled)、进度(帧/百分比/速度)、"
                     "结果(输出分辨率/耗时)、错误。")
def topaz_job_status(job_id: str) -> dict[str, Any]:
    with JOBS_LOCK:
        return _job_view(job_id)


@mcp.tool(description="列出本会话内启动过的全部任务及其状态。")
def topaz_job_list() -> dict[str, Any]:
    with JOBS_LOCK:
        items = []
        for jid, j in JOBS.items():
            items.append({
                "job_id": jid,
                "status": j["status"],
                "label": j.get("label"),
                "output": j["job"].get("output"),
                "elapsed": round(time.time() - j["started"], 1),
            })
        return {"ok": True, "count": len(items), "jobs": items}


@mcp.tool(description="取消一个正在跑的后台任务。")
def topaz_job_cancel(job_id: str) -> dict[str, Any]:
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if not j:
            return {"ok": False, "error": f"没有这个任务：{job_id}"}
        if j["status"] != "running":
            return {"ok": False, "error": f"任务已结束（{j['status']}），无需取消。"}
        j["cancel"].set()
        return {"ok": True, "job_id": job_id, "status": "cancelling"}


# --------------------------------------------------------------------------- #
# 工具：批量
# --------------------------------------------------------------------------- #

@mcp.tool(description=(
    "批量处理目录（后台队列，立即返回 batch_id）。写状态文件，支持失败重试与断点续跑："
    "再次用同一个 out_dir 调用即只处理未完成项。"
    "spec 与 topaz_enhance 的超分/插值/稳定参数同构，例如 "
    "{\"up\":{\"model\":\"iris-3\",\"scale\":2},\"fi\":{\"fps\":60},\"encode\":{\"codec\":\"hevc_nvenc\"}}。"
))
def topaz_batch(
    input_dir: str,
    out_dir: str | None = None,
    spec: dict[str, Any] | None = None,
    suffix: str = "_topaz",
    container: str = ".mp4",
    recursive: bool = True,
    retry_failed: bool = True,
    stop_on_error: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    try:
        env = get_env()
        files = te.find_videos(input_dir, recursive=recursive)
        if not files:
            return {"ok": False, "error": f"{input_dir} 下没有找到视频文件。"}

        spec = spec or {}
        if not any(k in spec for k in ("up", "fi", "stb", "raw_vf")):
            return {"ok": False, "error": "spec 里至少要给 up / fi / stb / raw_vf 之一。"}

        out_path = Path(out_dir) if out_dir else Path(input_dir) / "topaz_out"
        out_path.mkdir(parents=True, exist_ok=True)
        state_path = out_path / ".topaz-state.json"

        jobs: list[te.Job] = []
        for f in files:
            jobs.append(te.Job(
                input=str(f.resolve()),
                output=str(te.guess_output(f, out_path, suffix, container=container).resolve()),
                up=spec.get("up"), fi=spec.get("fi"), stb=spec.get("stb"),
                encode=spec.get("encode") or te.encode_for_codec("hevc_nvenc"),
                raw_vf=spec.get("raw_vf"), order=spec.get("order", "up,fi,stb"),
                name=f.stem,
            ))

        queue = te.QueueState.load_or_create(state_path, jobs)
        if not queue.jobs:
            queue.jobs = [j.to_dict() for j in jobs]
        todo = queue.pending(retry_failed=retry_failed)

        if dry_run:
            preview = []
            for jd in todo[:20]:
                j = te.Job.from_dict(jd)
                try:
                    p = te.build_plan(env, j)
                    preview.append({"input": Path(j.input).name, "filter": p.filter_chain,
                                    "out": f"{p.out_w}x{p.out_h}@{p.out_fps}"})
                except Exception as e:  # noqa: BLE001
                    preview.append({"input": Path(j.input).name, "error": str(e)})
            return {"ok": True, "dry_run": True, "total": len(files),
                    "pending": len(todo), "preview": preview}

        bid = uuid.uuid4().hex[:10]
        with JOBS_LOCK:
            JOBS[bid] = {
                "status": "running", "job": {"input": str(input_dir), "output": str(out_path)},
                "progress": {"phase": "queue", "pending": len(todo), "total": len(files)},
                "started": time.time(), "result": None, "error": "",
                "cancel": threading.Event(), "label": f"batch:{Path(input_dir).name}",
            }

        def on_event(kind: str, p: dict[str, Any]) -> None:
            with JOBS_LOCK:
                if bid not in JOBS:
                    return
                st = JOBS[bid]["progress"]
                if kind == "job_start":
                    st.update({"phase": "running", "index": p.get("index"),
                               "of": p.get("total"), "file": Path(p["job"]["input"]).name})
                elif kind == "progress":
                    st.update({"frame": p.get("frame"), "percent": p.get("percent"),
                               "speed": p.get("speed")})
                elif kind == "job_done":
                    st["last_ok"] = Path(p["job"]["output"]).name
                elif kind == "job_failed":
                    st["last_error"] = str(p.get("error", ""))[:300]

        def worker() -> None:
            try:
                summary = te.run_queue(env, queue, retry_failed=retry_failed,
                                       stop_on_error=stop_on_error, on_event=on_event)
                with JOBS_LOCK:
                    JOBS[bid]["status"] = "done" if summary["failed"] == 0 else "failed"
                    JOBS[bid]["result"] = summary
                    if summary["failed"]:
                        JOBS[bid]["error"] = f"{summary['failed']} 个任务失败，见状态文件"
            except Exception as e:  # noqa: BLE001
                with JOBS_LOCK:
                    JOBS[bid]["status"] = "failed"
                    JOBS[bid]["error"] = f"{type(e).__name__}: {e}"

        threading.Thread(target=worker, daemon=True, name=f"topaz-batch-{bid}").start()
        return {"ok": True, "batch_id": bid, "status": "running",
                "total": len(files), "pending": len(todo),
                "state_file": str(state_path), "poll_with": "topaz_job_status"}
    except Exception as e:  # noqa: BLE001
        return _err(e)


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()