# topaz-cli

Topaz Video AI 的命令行自动化封装。**推理全部交给 Topaz 自带的 ffmpeg**（`tvai_up` /
`tvai_fi` / `tvai_stb` 滤镜），本工具只负责：参数拼装、批量排队、进度回报、参数存档、MCP 接口。

仓库：<https://github.com/xianwins4ever-ux/topaz-cli>

```
┌─ 你 / Agent ─────────────────────────────┐
│  topaz-cli up in.mp4 --model iris-3 ...  │
│  mcp__topaz__enhance(...)                │
└───────────────┬──────────────────────────┘
                │ topaz_engine.py（拼命令 / 排队 / 进度 / 校验）
                ▼
        Topaz Video AI\ffmpeg.exe
        -vf tvai_up=... , tvai_fi=...
                │
                ▼
        hevc_nvenc / prores_ks / ...
```

---

## 为什么需要它

官方 ffmpeg 直接能用，但它是**单台机床**：

| 需求 | 裸 ffmpeg | 本工具 |
|---|---|---|
| 记 18 个参数名与取值范围 | 翻文档 | `topaz-cli models` / `params` 直接列 |
| 一次处理整个目录 | 自己写循环 | `batch`，带状态文件 |
| 断了要重跑 | 从头来 | `resume`，只补未完成 |
| 复现上次那组参数 | 翻聊天记录 | job JSON 存档，`run` 重放 |
| 让我（Agent）直接调 | 只能人敲 | MCP，11 个工具 |
| 参数拼错 | 静默出烂片 | 模型类型校验、未知参数直接报错 |

---

## 快速开始

```powershell
cd D:\AgentHub\_tools\topaz-cli

# 1. 环境自检（第一次必跑）
python topaz_cli.py doctor

# 2. 看有什么模型
python topaz_cli.py models --kind upscale

# 3. 先干跑，确认命令
python topaz_cli.py plan in.mp4 -o out.mp4 --model iris-3 --scale 2 --noise 0.15 --blend 0.12

# 4. 真跑
python topaz_cli.py up in.mp4 -o out.mp4 --model iris-3 --scale 2 --noise 0.15 --blend 0.12
```

`python topaz_cli.py <子命令> -h` 看该子命令的全部参数。

---

## CLI 子命令

| 子命令 | 作用 |
|---|---|
| `doctor` | 环境自检：安装路径、ffmpeg 版本、tvai 滤镜、模型数量、编码器 |
| `models` | 列出模型（`--kind upscale/interpolate/estimate/pose/stabilize`），含专属参数范围 |
| `params` | 列出 5 个 tvai 滤镜的全部 AVOption 名 |
| `probe` | 读媒体信息 |
| `up` / `fi` / `stb` | 单步处理 |
| `enhance` | 任意组合（默认 up,fi,stb 顺序） |
| `plan` | 只生成命令不执行 |
| `batch` | 批量处理目录 |
| `run` | 执行 job JSON |
| `resume` | 从状态文件断点续跑 |

---

## 参数全表

### 超分 `tvai_up`

| 参数 | 范围 | 说明 |
|---|---|---|
| `--model` | 见 `models` | 模型短名，如 `iris-3` `prob-4` `ahq-12`；只写家族名（`iris`）自动取最高版本 |
| `--scale` | 0-4 | 放大倍数。用 `--w/--h` 时自动归 0。**单次 tvai_up 最多 4x**，超出的部分自动拆成多过链式 |
| `--w` `--h` | — | **精确输出尺寸**（想输出 3840×2160 就靠这两个） |
| `--device` | -2/-1/0,1.. | -2 自动，-1 CPU，`0.1.3` 多卡 |
| `--instances` | 0-3 | 额外模型实例，提吞吐 |
| `--vram` | 0.1-1 | 显存上限比例 |
| `--estimate` | 帧数 | 自动参数估测，**默认 0=关闭**，保证手调参数不被覆盖 |
| `--preblur` | -1..1 | 抗锯齿 / 去模糊。负值治摩尔纹，正值治镜头模糊 |
| `--noise` | -1..1 | 去 ISO 噪点 |
| `--details` | -1..1 | 恢复被机内降噪抹掉的细节 |
| `--halo` | -1..1 | 去锐化白边 |
| `--blur` | -1..1 | 额外锐化（正值更锐） |
| `--compression` | -1..1 | 去编码块状/mosquito 噪 |
| `--prenoise` | 0-0.1 | 输入前加噪 |
| `--grain` | 0-0.1 | 输出加颗粒（防塑料感） |
| `--gsize` | 0-5 | 颗粒尺寸 |
| `--kcolor` | 0/1 | 模型要求时做额外校色 |
| `--blend` | 0-1 | 与原始画面混合比例（**防塑料脸的关键**） |
| `--param K=V` | — | 模型专属参数，可多次 |

### 插值 `tvai_fi`

| 参数 | 说明 |
|---|---|
| `--fi-model` | `chr-2`(Chronos) / `apo-8`(Apollo) / `aion-1` / `chf-3` ... |
| `--fps` | 目标帧率，如 60 |
| `--slowmo` | 慢放倍数 0.1-16（只给 slowmo 时自动换算 fps） |
| `--rdt` | 重复帧剔除阈值，-0.01..0.2，≤0 不剔除 |
| `--fi-param K=V` | 插帧模型专属参数 |

> `fps` 与 `slowmo` **至少给一个**，否则报错（裸传 fps=0 会有解析警告）。

### 稳定 `tvai_stb`

| 参数 | 说明 |
|---|---|
| `--stb-model` | 默认 `ref-2` |
| `--stb-full` | 1 全画幅合成 / 0 自动裁切 |
| `--stb-smoothness` | 轨迹平滑 0-16 |
| `--stb-dof` | 四位数开关：旋转/水平摇/垂直摇/缩放，如 `1111` |
| `--stb-roll` | 卷帘快门校正 0/1 |
| `--stb-reduce` | 抖动抑制 0-5 |
| `--stb-cs` | 画布放大 1-8 |
| `--stb-cache` | 内存缓存 0-256 |

### 编码

| 参数 | 说明 |
|---|---|
| `--codec` | 默认 `hevc_nvenc`。**没有 libx264**：用 `hevc_nvenc/h264_nvenc/hevc_qsv/hevc_amf/prores_ks/libvpx-vp9/libaom-av1` |
| `--preset` `--cq` `--bitrate` | 按编码器自动映射（nvenc: `-rc vbr -cq`；qsv: `-global_quality`；amf: `-rc cqp`） |
| `--pix-fmt` | 默认 `yuv420p`（奇数宽高自动校正为偶数） |
| `--audio` | `copy`(默认) / `aac` / `none` / 编码器名 |
| `--extra-arg` | 追加任意 ffmpeg 参数，可多次 |
| `--tag-colors` | 强制写 bt709 色彩标记 |

### 通用

`--start` / `--end` 只处理片段 · `--raw-vf` 追加任意滤镜（逃生口） · `--order` 滤镜顺序 ·
`--dry-run` 只打印命令 · `--json` 机器可读输出 · `--no-progress` 关进度条。

---

## 常用配方

```powershell
# 低清老片 2x 修 + 提到 60fps
python topaz_cli.py enhance old.mp4 -o old_fixed.mp4 `
  --model prob-4 --scale 2 --noise 0.3 --details 0.2 --compression 0.3 --halo 0.15 `
  --grain 0.012 --gsize 1.2 --blend 0.15 --fps 60

# 人像特写（Iris 专治脸），防塑料皮肤
python topaz_cli.py up face.mp4 -o face_4k.mp4 `
  --model iris-3 --w 3840 --h 2160 --blend 0.2 --grain 0.01 -p recover_details=0.6

# 动画 / CG（不是实拍）
python topaz_cli.py up anime.mp4 -o anime_2x.mp4 --model gcg-5 --scale 2 --blend 0.05

# 纯降噪不放大（Nyx）
python topaz_cli.py up noisy.mp4 -o clean.mp4 --model nyx-3 --scale 1 --noise 0.6 --blend 0.1

# 只做慢动作：4 倍慢放，保持流畅
python topaz_cli.py fi skate.mp4 -o skate_slow.mp4 --fi-model chr-2 --slowmo 4

# 抖动素材先稳定，再超分（顺序互换）
python topaz_cli.py enhance shaky.mp4 -o steady_2x.mp4 `
  --stb-model ref-2 --stb-smoothness 8 --model ahq-12 --scale 2 --order stb,up

# 隔行老录像带（Dione 族专治隔行）
python topaz_cli.py up vhs.mp4 -o vhs_hd.mp4 --model dtd-4 --w 1920 --h 1080

# 无损中间片交给剪辑软件
python topaz_cli.py up clip.mp4 -o clip_prores.mov --model iris-3 --scale 2 `
  --codec prores_ks --profile 3 --audio aac --container .mov
```

---

## 批量与断点续跑

```powershell
# 整个目录，递归，输出到 ./out
python topaz_cli.py batch .\clips --out-dir .\out --model iris-3 --scale 2 --fps 60

# 先看会怎么处理（不执行）
python topaz_cli.py batch .\clips --out-dir .\out --model iris-3 --scale 2 --dry-run

# 中途 Ctrl+C 或出错后：重跑同一条命令即跳过已完成
# 也可显式续跑
python topaz_cli.py resume .\out\.topaz-state.json
```

状态文件 `.topaz-state.json` 记录每个输出文件的成败与完整参数。**失败重试默认开**，
`--no-retry` 可关；`--stop-on-error` 首个失败即停。

### 参数存档 / 复现

```powershell
# 把这次的完整参数导出（--json 返回 job 字段）
python topaz_cli.py plan in.mp4 -o out.mp4 --model iris-3 --scale 2 --json > job.json

# 之后原样重放
python topaz_cli.py run job.json
```

---

## MCP server

11 个工具，stdio 传输：

| 工具 | 作用 |
|---|---|
| `topaz_doctor` | 环境自检 |
| `topaz_probe` | 媒体信息 |
| `topaz_list_models` | 模型 + 专属参数范围 |
| `topaz_plan` | 只生成命令 |
| `topaz_enhance` | 同步执行（短片段） |
| `topaz_run_spec` | 吃完整 job JSON |
| `topaz_run_async` | 后台执行，返回 `job_id` |
| `topaz_job_status` | 查进度 / 结果 |
| `topaz_job_list` | 列任务 |
| `topaz_job_cancel` | 取消 |
| `topaz_batch` | 批量（后台队列 + 断点续跑） |

### 注册到 DSH

在 `~/.dsh/profiles/web/cordis.patch.yml` 末尾追加（注意必须是 `- insert:` 包裹，
否则报 `entry "mcp-topaz" not found` 并被静默丢弃）：

```yaml
- insert:
    - id: mcp-topaz
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: topaz
        transport: stdio
        command: 'C:\Users\xianw\AppData\Local\Python\pythoncore-3.14-64\python.exe'
        cwd: 'D:\AgentHub\_tools\topaz-cli'
        args: [ 'D:\AgentHub\_tools\topaz-cli\topaz_mcp.py' ]
```

> **已在本机写入**（`~/.dsh/profiles/web/cordis.patch.yml`，插入前有备份
> `cordis.patch.yml.bak-topaz-*`）。**重启 DSH 后**工具名 `mcp__topaz__*` 出现。
> `cwd` 是必需的：NVENC 会在工作目录下建空的 `NVIDIA Corporation\umdlogs`，
> 指到本项目里已经被 `.gitignore` 吃掉。

### 注册到 Codex（桌面版 / CLI 通用）

在 `~/.codex/config.toml` 末尾追加：

```toml
[mcp_servers.topaz]
command = 'C:\Users\xianw\AppData\Local\Python\pythoncore-3.14-64\python.exe'
args = ['D:\AgentHub\_tools\topaz-cli\topaz_mcp.py']
cwd = 'D:\AgentHub\_tools\topaz-cli'
startup_timeout_sec = 60
```

> **已在本机写入**（`~/.codex/config.toml`，改前备份 `config.toml.bak-topaz-*`）。
> 注意 TOML 单引号字符串是**字面量**，路径里写单反斜杠 `\`，不要写成 `\\`。
> Codex 只在启动/新会话时读配置；写入时正在跑的任务不受影响，**下次重启 Codex 后**生效。

### 注册到 Claude Desktop / Cursor

```json
{
  "mcpServers": {
    "topaz": {
      "command": "python",
      "args": ["D:\\AgentHub\\_tools\\topaz-cli\\topaz_mcp.py"]
    }
  }
}
```

### 自测

```powershell
python test_mcp.py            # 27 项断言，会真跑一次超分
```

---

## 踩坑清单（都是实测撞到的）

1. **没有 libx264**。Topaz 的 ffmpeg 编译未启用 gpl，输出 H.264 走 `h264_nvenc` / `h264_qsv` /
   `h264_amf`。传 `--codec libx264` 会直接报错并给出替代建议。
2. **模型目录要靠环境变量**。`TVAI_MODEL_DIR` / `TVAI_MODEL_DATA_DIR` 指向
   `C:\ProgramData\Topaz Labs LLC\Topaz Video AI\models`，否则 `No such filter: tvai_up`。
   本工具自动注入，手动敲 ffmpeg 时要自己设。
3. **`estimate` 默认会覆盖手调**。GUI 里 Auto 是开的；CLI 侧本工具默认 `estimate=0`。
   想要自动估测就显式 `--estimate 20`。
4. **`scale` 与 `w/h` 互斥**。同时给会打架，本工具自动把 `scale` 归零。
5. **模型专属参数带空格没法写进 filtergraph**。`parameters=Add Noise=0.03` 解析失败；
   必须用蛇形内部名 `-p add_noise=0.03`。且 dll 侧不校验键名，写错会**静默忽略**——
   值不确定就先跑一帧比对画面。
6. **`tvai_fi` 的 fps=0 会刷警告**。本工具要么显式给 `fps`，要么用 `slowmo` 自动换算。
7. **NVENC yuv420p 要求偶数宽高**。奇数会被自动校正并提示。
8. **模型类型不能混用**。`chr-2`（插帧）传进 `--model` 会报错，提示它属于 `tvai_fi`。
9. **`tvai_up` 单次最大 4x，超了会静默钳制**。实测 320×240 给 `w=3840 h=2160`（12x），
   出来只有 1280×960（正好 4x），不报错。本工具检测到目标 >4x 会自动拆成多过链式放大：
   `tvai_up=scale=4,tvai_up=w=3840:h=2160`。**注意多过会叠加耗时**（但比“被钳制后再说”快）。
10. **`tvai_up` 的 w/h 只决定比例，保持宽高比**。源 320×240（4:3）要 3840×2160（16:9），
    tvai_up 会给 3840×2880，不是 2160。本工具检测到比例不一致会末级补
    `scale=3840:2160:flags=lanczos` 拉成精确尺寸（有损，能接受就用 `--raw-vf` 调整）。
11. **奇数宽高会被 yuv420p 拒绝**。本工具最后补 `scale=偶数` 并提示。

---

## 实测数据（参考）

本机 RTX 4070 Laptop，24 帧 320×240 测试片：

| 任务 | 耗时 |
|---|---|
| 2x 超分 `ahq-12` + 插到 48fps（`chr-2`） | 7.1s |
| 2x 超分 `ahq-12` 单过 | ~3s |
| 12x 链式到 3840×2160（`ahq-12`，2 过） | 28.3s |
| prores_ks 2x（`iris-3`） | 3.2s |
| 2x 批量 2 个文件（`ahq-12`） | 11.6s + 2.8s |

（都含模型加载。真实素材帧数多，按比例放大。）

---

## 文件结构

```
topaz-cli/
├── topaz_engine.py   核心：探测 / 模型库 / 拼滤镜 / 执行 / 进度 / 队列
├── topaz_cli.py      命令行入口（0 第三方依赖）
├── topaz_mcp.py      MCP server（依赖 `pip install mcp`）
├── test_mcp.py       MCP 自测（27 断言）
└── README.md
```

`topaz_engine.py` 与 `topaz_mcp.py` **不重复实现任何逻辑**，MCP 层只是 engine 的薄壳。

依赖：CLI 零第三方依赖；MCP 层需要 `mcp` 包（`pip install mcp`，实测 2.3.0）。

环境：Windows + Topaz Video AI 7.x，Python 3.10+；TTY 下进度条需要 UTF-8
（脚本已内置 `sys.stdout.reconfigure`）。