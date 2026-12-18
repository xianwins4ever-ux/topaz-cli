"""topaz MCP server 自测：起 stdio server → 列工具 → 逐个调用关键工具。

用法：python test_mcp.py [测试视频路径]
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from mcp import Client, StdioServerParameters

HERE = Path(__file__).resolve().parent
SERVER = HERE / "topaz_mcp.py"

sys.path.insert(0, str(HERE))
import topaz_engine as te  # noqa: E402

PASS, FAIL = [], []


def ensure_test_video() -> Path:
    """自测用视频：命令行给了就用；否则自动生成一个 1 秒 320x240 测试片。"""
    if len(sys.argv) > 1 and Path(sys.argv[1]).exists():
        return Path(sys.argv[1]).resolve()
    local = HERE / "test_src.mp4"
    if local.exists():
        return local
    tmp = Path(tempfile.mkdtemp(prefix="topaz-selfcheck-")) / "test_src.mp4"
    env = te.discover()
    for codec in ("hevc_nvenc", "h264_nvenc", "hevc_qsv", "h264_amf", "prores_ks"):
        cmd = [str(env.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
               "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=1",
               "-c:v", codec, str(tmp)]
        r = subprocess.run(cmd, capture_output=True, text=True, env=env.child_env())
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            return tmp
    raise SystemExit("无法生成自测视频，请把视频路径作为参数传入：python test_mcp.py <video>")


VIDEO = str(ensure_test_video())


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"  [{detail}]" if detail and not cond else ""))


def payload(res) -> dict:
    """把 CallToolResult 的 content 还原成 dict。"""
    try:
        if res.structuredContent:
            return res.structuredContent
    except Exception:
        pass
    for c in res.content or []:
        text = getattr(c, "text", None)
        if text:
            try:
                return json.loads(text)
            except Exception:
                return {"raw": text}
    return {}


async def main() -> int:
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)])

    async with Client(params) as client:
        print("\n[1] 工具清单")
        tools = (await client.list_tools()).tools
        names = sorted(t.name for t in tools)
        print("   ", ", ".join(names))
        check("工具数量 >= 11", len(tools) >= 11, str(len(tools)))
        for need in ("topaz_doctor", "topaz_probe", "topaz_list_models", "topaz_plan",
                     "topaz_enhance", "topaz_run_spec", "topaz_run_async",
                     "topaz_job_status", "topaz_job_list", "topaz_job_cancel", "topaz_batch"):
            check(f"  含 {need}", need in names)

        print("\n[2] topaz_doctor")
        d = payload(await client.call_tool("topaz_doctor", {}))
        check("doctor ok", d.get("ok") is True, str(d.get("error"))[:200])
        check("滤镜通过", d.get("filters_ok") is True)
        print("    models:", d.get("models"))
        print("    encoders:", d.get("encoders"))

        print("\n[3] topaz_list_models(kind=upscale)")
        m = payload(await client.call_tool("topaz_list_models", {"kind": "upscale"}))
        check("models ok", m.get("ok") is True)
        ids = [x["id"] for x in m.get("models", [])]
        check("含 iris-3", "iris-3" in ids)
        check("含 prob-4", "prob-4" in ids)
        print(f"    {len(ids)} 个 upscale 模型")

        print(f"\n[4] topaz_probe({Path(VIDEO).name})")
        p = payload(await client.call_tool("topaz_probe", {"path": VIDEO}))
        check("probe ok", p.get("ok") is True, str(p.get("error"))[:200])
        print(f"    {p.get('width')}x{p.get('height')} @ {p.get('fps')}fps, {p.get('frames')} 帧")

        print("\n[5] topaz_enhance(dry_run=True)")
        out = str(Path(tempfile.mkdtemp(prefix="topaz-selfcheck-out-")) / "mcp_test_out.mp4")
        e = payload(await client.call_tool("topaz_enhance", {
            "input": VIDEO, "output": out,
            "model": "iris-3", "scale": 2, "noise": 0.15, "blend": 0.12,
            "fps": 48, "dry_run": True,
        }))
        check("干跑 ok", e.get("ok") is True, str(e.get("error"))[:300])
        chain = (e.get("plan") or {}).get("filter_chain", "")
        print("    chain:", chain)
        check("含 tvai_up", "tvai_up=" in chain)
        check("含 tvai_fi", "tvai_fi=" in chain)
        check("scale 已归零", "scale=0" in chain)

        print("\n[6] 参数错误应被拦截")
        bad = payload(await client.call_tool("topaz_enhance", {
            "input": VIDEO, "output": out, "model": "not-a-model", "scale": 2, "dry_run": True,
        }))
        check("未知模型被拒", bad.get("ok") is False)
        print("    ", str(bad.get("error"))[:120])

        bad2 = payload(await client.call_tool("topaz_enhance", {
            "input": VIDEO, "output": out, "model": "chr-2", "scale": 2, "dry_run": True,
        }))
        check("插帧模型误用于超分被拒", bad2.get("ok") is False)
        print("    ", str(bad2.get("error"))[:120])

        print("\n[7] topaz_run_async + 轮询")
        a = payload(await client.call_tool("topaz_run_async", {
            "input": VIDEO, "output": out,
            "model": "ahq-12", "scale": 2,
        }))
        check("async 启动 ok", a.get("ok") is True, str(a.get("error"))[:300])
        jid = a.get("job_id", "")
        print("    job_id:", jid)

        last = ""
        for _ in range(120):
            await asyncio.sleep(0.5)
            s = payload(await client.call_tool("topaz_job_status", {"job_id": jid}))
            st = s.get("status")
            if st != last:
                print(f"    status={st} progress={json.dumps(s.get('progress'), ensure_ascii=False)[:120]}")
                last = st
            if st in ("done", "failed", "cancelled"):
                break
        check("async 跑完", last == "done", f"最终 {last}: {s.get('error')}")
        oi = ((s.get("result") or {}).get("output_info") or {})
        if oi:
            print(f"    输出 {oi.get('width')}x{oi.get('height')} {oi.get('codec')}")

        print("\n[8] topaz_job_list")
        jl = payload(await client.call_tool("topaz_job_list", {}))
        check("job_list ok", jl.get("ok") is True)
        print(f"    {jl.get('count')} 个任务")

    print("\n" + "=" * 60)
    print(f"PASS {len(PASS)} / FAIL {len(FAIL)}")
    if FAIL:
        for f in FAIL:
            print("  失败:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))