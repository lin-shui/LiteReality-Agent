# 从 iPhone 扫描到 MuJoCo 场景：整条链怎么串起来

这份文档把 LiteReality-Agent 的六个阶段、iPhone 侧要做什么、机器上要准备什么，串成一条
可以照着走的线。标 **[实测]** 的是 2026-12-01 在这台 Mac 上跑出来 / 读代码确认的；其余是
流程说明。

一句话版本：

```bash
# 1) 拍：iPhone 上的 LiteReality Scanner 扫一间房，导出到「文件」
# 2) 传：AirDrop 到 Mac，落到 ~/scans/<room>/
# 3) 验：扫一眼产物是否齐全（不花钱，30 秒）
uv run python scripts/capture/scan_doctor.py ~/scans/<room>
# 4) 跑：六个阶段一把过
uv run litereality run ~/scans/<room>
# 5) 看：浏览器里走一圈；仿真场景在 run/<room>/realism_authoring/mujoco/scene.xml
uv run litereality view run/<room>
```

---

## 1. 链条长什么样

```text
iPhone (LiDAR + RoomPlan)          Mac                               产物
─────────────────────────          ──────────────────────────────    ────────────────────────────────
LiteReality Scanner 扫房      →    ingest      抓取解析                run/<room>/scene_init/obj_stage/
   frame_*.jpg                      reconstruct 物体 → GLB              object_init/（crops、参考图、
   depth_*.png                      seed        确定性种子房             场景数据）
   frame_*.json                     author      智能体改 Room.py       run/<room>/realism_authoring/
   conf_*.png                       publish     编译 + QC                 room/、room_preview/Room.glb
   pointcloud.pcd                   simulate    导出 MJCF/URDF          run/<room>/realism_authoring/
   room.usdz                                                              mujoco/scene.xml
```

六个阶段由 `PipelineRunner` 串起来，状态写在 `run/<room>/.litereality/pipeline.json`：
**断了可以接着跑，不用从头来**。每个阶段都有自己的「完成判据」（`is_complete`），所以
「重跑」默认只会补没做完的那一段。

| 阶段 | 读什么 | 写什么 | 完成判据（不满足就重跑） | 需要 |
|---|---|---|---|---|
| `ingest` | 扫描目录 | `scene_init/obj_stage/object_init/**` | `object_init_summary.json` + `object_refs/` + `layout_baseline.json` + 布局校验通过 | 扫描本身；参考图要 `OPENAI_API_KEY`（没有则退化成裁图，见 §9） |
| `reconstruct` | 参考图 | `obj_stage/reconstructed_objs/*.glb` | GLB 存在且通过 mesh QC | TRELLIS（Modal 或本地 24GB GPU） |
| `seed` | 扫描 + GLB | `scene_init/scene_stage/room_init/room/` | 种子 `Room.py` 可编译 | Blender |
| `author` | 种子房 + 扫描 | `realism_authoring/room/` | 智能体会话产出可编译的 `Room.py` | `codex`（默认）/ `claude` + Blender |
| `publish` | 作者房 | `room_preview/Room.glb`、`Room.blend`、`scene.json` | QC 通过 + 编译产物存在 | Blender、python-fcl |
| `simulate` | `Room.py` + `room_layout.json` + `Room.glb` + 每个物体的 `sim/*.physics.json` | `mujoco/scene.xml` | `scene.xml` 存在（**非必需阶段**，失败不毁掉房间） | mujoco、coacd |

`simulate` 排在最后且 `required=False`：房间做完没进 simulator 也算完成，所以它挂了不会把
publish 一起判死。

## 2. iPhone 侧：拍什么、怎么拍

**设备。** RoomPlan 需要 LiDAR：iPhone Pro / iPad Pro。扫描 App 是
[LiteReality Scanner](https://apps.apple.com/gb/app/litereality/id6774158260)（免费）。

**一间房一次扫描。** 扫描是按房间组织的：`room.usdz` 是这间房的墙/门/窗/家具盒子，帧是这间
房里的 RGB-D。跨房间一次扫会把墙拼成一间大房，别这么干。

**走位**（决定后面 3D 好不好看，比任何参数都值钱）：

- 贴着房间中间走一圈 360°，再沿墙补一圈；速度慢到「画面不糊」。
- 镜头**斜向下 20–30°**，让地面和被扫物体的正面都进画面；每件家具至少要在 3–5 帧里露出正面。
- 门、窗、柜门这些要重建开口/铰链的地方，**正对着多停两秒**。
- 距离物体 0.5–1.5 m；太近容易被裁掉，太远深度噪声大。
- 避开镜子、玻璃幕墙、窗外强光：LiDAR 在这些表面会打空。
- 光线均匀比亮重要，暗角里的柜子会被当成墙。

**导出。** 扫描结束后从 App 里导出到「文件」/ AirDrop。一次导出是一个文件夹，里面的东西
**[实测]**（对照官方 `example-scans/office_room`）：

```text
office_room/
├── frame_00000.jpg …          # 1920×1440 RGB，约 0.2–0.7 MB/帧
├── frame_00000.json …         # intrinsics (3×3) + cameraPoseARFrame (4×4)
├── depth_00000.png …          # 256×192，16-bit，单位毫米
├── conf_00000.png …           # 深度置信度（可选）
├── pointcloud.pcd             # DATA ascii/binary；binary_compressed 不支持
├── room.usdz                  # RoomPlan 结果（有的版本嵌在 roomplan/ 下）
├── scan_label.json / scan_thumbnail.jpg   # 可选，方便以后找
```

一间办公室约 **59 帧 / 30 MB**，全程 1–3 分钟。

## 2.5 那个 key 到底是干什么的

一句话：**它只负责把「扫描里的裁图」洗成「一张干净的单物体图」**，这是 TRELLIS 唯一吃的东西。

- 代码：`pipeline/scene_init/ingest/references/image_gen.py`，`gpt-image-2`，1024×1024，
  `quality=medium`（`$LR_OPENAI_IMAGE_QUALITY` 可调），走 **image edit** 接口：
  输入是这一物体的「证据拼图」`input2imagegen.jpg`（一张大裁图 + 三张备选）加一段提示词，
  输出是 1024 黑底、只含该物体的 `reference_1024.png`。
- 每个物体一次、每个门窗开口一次、每个椅簇一次（不是每把椅子）。
  并行度 `$LR_IMAGE_WORKERS`（默认 20）；官方说法整场 **< $1**，代码会按 usage 记 `_cost_usd`。
- 没有 key 的两种退化：`--skip-image-generation` 或调用失败 `[error_fallback]`，都会把**证据拼图本身**
  当参考图。后果不是"稍微糙一点"：拼图里有多视图和多件家具，TRELLIS 会照着拼图造形，
  出来的网格是薄片（见 §7.5 的实测截图）。门窗开口更严重——没有参考图就**一个都建不出来**，
  `reconstruct` 因此判定 incomplete、退出码 1。
- 它**不参与**提取、布局、路由、seed、author、publish、simulate。authoring 用的是
  `claude` / `codex` 这两个已登录的 CLI，和这个 key 无关。
- 换成 Gemini 也行：`GEMINI_API_KEY` + `LR_IMAGE_PROVIDER=gemini`（模型名以 `gemini-` 开头会自动切）。

### 2.6 本地替代：Qwen-Image-Edit 2511 + ComfyUI [实测]

不用付费 key 也能把参考图洗干净，前提是 **ComfyUI 里挂 Qwen-Image-Edit 2511**。spark 上已经有：
`models/diffusion_models/qwen_image_edit_2511_fp8mixed.safetensors` + `qwen_2.5_vl_7b_fp8_scaled`
+ `qwen_image_vae`，ComfyUI 只监听 `127.0.0.1:8188`，所以 Mac 上先开隧道：

```bash
ssh -N -L 8188:127.0.0.1:8188 spark      # 保持这个终端
uv run python scripts/remote/comfy_qwen_edit.py \
  -i run/<room>/.../parsed_images/<room>/Table0/frame_39_ranking_1.jpg \
  -o run/<room>/refs_qwen/Table0.png --steps 20 --cfg 3.0 \
  --prompt "Keep only the round wooden table ... solid pure black background."
# 130 s / 张，944×1104，fp8，GB10
```

**关键不是模型而是图里的四个节点**（少一个就退化成 text-to-image，输出和输入毫无关系）：

| 节点 | 作用 |
|---|---|
| `TextEncodeQwenImageEditPlus`（`image1`） | 参考图从这里进 |
| `FluxKontextImageScale` | 把参考图缩到模型训练过的尺寸 |
| `FluxKontextMultiReferenceLatentMethod`（`index_timestep_zero`） | 参考 latent 的时间索引方式 |
| `ModelSamplingAuraFlow`（shift 3.1）+ `CFGNorm`（1.0） | Qwen-Image 的采样 shift 与 cfg 归一化 |

踩坑顺序（都试过）：把证据拼图整张丢进去 → 只把拼图重绘一遍；只给 LoadImage→VAEEncode→KSampler
→ 模型完全无视参考图、凭空造一张新场景；补齐上面四个节点后一次就对。

**接进流水线（已完成）**：`references/comfy_backend.py` 实现了上面那张图，`image_gen.resolve_provider()`
多了 `comfy` 这个选项，于是只要两行 `.env`：

```dotenv
LR_IMAGE_PROVIDER=comfy
LR_IMAGE_WORKERS=1     # 一张卡排队跑，别像 hosted 那样并发 20
```

走同一条 `generate_reference()` 通路：`normalize_reference()` 照样把黑底裁成 1024 居中，telemetry 照样记
`cost_usd=0.0`。实测 128–141 s/张。

**prompt 是第二个坑**：流水线给 hosted 模型写的是「分析型长提示」（描述证据拼图、说明 chairs 是别的物体），
Qwen-Image-Edit 会把它当描述、老老实实把椅子画进去。本地 provider 换成一句祈使句：
「Keep only the {类别} ({名字})。Remove everything else … pure black background.」——同一张裁图，
结果立刻干净。`subject_hint` 参数就是为此加的。

**第三个坑：ComfyUI 不放手就会把 TRELLIS 挤爆。** ComfyUI 跑完不会卸载模型（Qwen-Image-Edit
常驻 ~20 GB），接着跑 TRELLIS 会直接 `CUDA error: out of memory`。两个阶段之间先让它松手：

```bash
curl -s -X POST http://127.0.0.1:8188/free \
  -H "Content-Type: application/json" -d '{"unload_models":true,"free_memory":true}'
```


## 2.7 智能体用哪个 harness：claude / codex / dsh [实测]

authoring、门窗、分类、椅型判定全是「把模型放进目录、给它文件工具、读它的事件流」。仓库把这层抽成了
`agent/providers/`，按角色用环境变量选：

```dotenv
LR_<ROLE>_PROVIDER  >  LR_AGENT_PROVIDER  >  默认（author/materials/quality/refine=codex，其余=claude）
```

三个 harness 的现实差别：

| harness | 怎么跑 | 工具 | 这台机器上 |
|---|---|---|---|
| `claude` | `claude_agent_sdk`，进程内 | capability tools 进程内 | ❌ 指向的本地网关 `10.8.0.3:8080` 已死 → 每次调用空等到超时（`sample` 抓栈：主线程挂在 `kevent64`） |
| `codex` | `codex exec --json`，子进程 + stdio MCP | capability tools 走 MCP | ❌ `codex exec` 拒绝订阅登录：「API key login is required, but ChatGPT is currently being used」 |
| `dsh` | `dsh headless --json`，子进程 | 只用 DSH 自带的 read/write/edit/bash | ✅ deepseek-flash，NDJSON 事件（`session/status/thinking/tool_call/tool_result/text/final`） |

`dsh` 是这次新加的（`agent/providers/dsh.py`，注册进 `PROVIDERS`）：事件名归一化成 Claude 的词表
（`read→Read`、`edit→Edit`、`bash→Bash`），因为 `author.py` 认的是那套名字；step budget 是硬停（没有
pre-tool hook）；capability tools **还没桥接**——需要 `inproc_tools` 的 `refine_objects` 得换 harness。

实测：给一个临时目录、让它读 `Room.py` 再改一行，`Read → Edit → Read` 三步做完、文件确实被改。
它需要 `DEEPSEEK_API_KEY`，provider 会先看环境变量、再看 `~/.dsh/.credentials.yaml`。

**给 DSH 配 Blender 工具（比 MCP 桥接省事）[实测]**。DSH 自己就有 `dsh-blender` 插件（23 个 helper：
建模/渲染/预览/导入导出/分析），只是默认的 `headless` profile 没装它。做法：

```bash
# 1) Blender 必须在 PATH 上，否则插件报 "spawn blender ENOENT"
ln -sf /Applications/Blender.app/Contents/MacOS/Blender /opt/homebrew/bin/blender

# 2) 给流水线单独建一个 profile：headless + dsh-blender
dsh --profile lr --from-default-profile headless
dsh plugin --profile lr add dsh-blender@^0.2.4
```

`agent/providers/dsh.py` 默认就用 `lr`（`$LR_DSH_PROFILE` 可覆盖，找不到则退回 `headless`）。实测一条
headless 会话：

```
tool: blender_status
RESULT: available=true version=Blender 5.1.2
```

也就是说 agent 在会话里能直接建/渲染/导出房间，不必等 MCP 工具桥。仍然缺的是仓库的 **VLM `critic`**
（看图打分）——那一步得靠 `author` 用 claude，或者把 critic 也包成 CLI 让 agent 用 bash 调。

## 3. 从手机到 Mac

1. AirDrop / iCloud「文件」把整个文件夹拷到 Mac。
2. 放到扫描根目录下，**文件夹名就是房间名**。用 ASCII、不带空格——下游按目录名派生 run 树，
   中文名在子进程里会被清洗成 `_`，容易和 run 目录名对不上：

   ```bash
   mkdir -p ~/scans
   # 假设 AirDrop 到了「下载」：
   mv ~/Downloads/office_room ~/scans/living-room
   ```

3. 如果拿到的是 zip，解压后要确保 `frame_*.jpg` 直接躺在 `~/scans/living-room/` 里，
   而不是再套一层（`living-room/living-room/frame_*.jpg` 也能跑，只是房间名会变成内层名字）。

`LR_SCANS_DIR` 指向这个根目录（默认是仓库里的 `scans_uploaded/`）。用绝对路径传给 CLI 也行，
扫描名会取文件夹名，产物仍然落在 `run/<房间名>/`。

## 4. 跑之前先体检

**[实测]** 新加的 `scripts/capture/scan_doctor.py` 把 `ingest` 真正会读的每一样东西都查一遍，
外加机器侧的前置条件，30 秒、不花钱：

```bash
uv run python scripts/capture/scan_doctor.py ~/scans/living-room
uv run python scripts/capture/scan_doctor.py ~/scans/living-room --env-only   # 只看机器
uv run python scripts/capture/scan_doctor.py ~/scans/living-room --json       # 给脚本用
```

它检查的每一条都对应上游一句报错：缺 `room.usdz` → `Missing room.usdz under …`；缺
`depth_*.png` → `no readable depth_*.png`；PCD 是 `binary_compressed` → `extract_scene`
直接拒绝；帧没有配对 JSON → `load_frame_info` 在 `intrinsics` 上炸。失败**退出码 1**，
可以直接接进 CI 或脚本里当闸门。

体检项：

- 扫描：`room.usdz`、帧数、`frame_*.jpg`/`.json`/`depth_*.png` 三者的下标配对、深度位深与
  尺寸、Pose JSON 的两个必备键、几何来源（`pointcloud.pcd` / `textured_output.obj` / 深度反投影）。
- 机器：`.env`、图像生成 key、`BLENDER_PATH` 指向**安装目录**（不是二进制）、Modal 或本地
  TRELLIS、`claude`/`codex` 是否在 PATH、`uv`、`.venv` 是否装好、磁盘余量。

## 5. 机器准备（一次性）

```bash
# 依赖（见第 8 节：国内网络要先换索引，否则 300+ MB 的包会跑到天荒地老）
uv sync --frozen --extra modal --group dev

cp .env.example .env
```

`.env` 里至少要填：

| 变量 | 作用 | 从哪来 |
|---|---|---|
| `OPENAI_API_KEY` | 每个物体的干净参考图（整场 < $1）。没有它 ingest 照样跑完，只是每个物体退化成用裁图当参考 | platform.openai.com |
| `BLENDER_PATH` | 安装**目录**，本机已定为 `/Applications/Blender.app/Contents/MacOS` | blender.org（见下方安装记录） |
| `MODAL_TOKEN_ID` / `MODAL_TOKEN_SECRET` | TRELLIS（图→3D）+ GroundingDINO 托管推理，Mac 上不需要本地 GPU | modal.com/settings/tokens |
| `LR_SCANS_DIR` | 扫描根目录 | 你的 `~/scans` |

**Blender 安装记录 [实测]**。选 5.1 而不是最新的 5.3，因为仓库写明「tested on 5.1」，少一个变量。
macOS arm64 的 dmg 里就是一个 `Blender.app`，装到标准位置即可：

```bash
curl -LO https://download.blender.org/release/Blender5.1/blender-5.1.2-macos-arm64.dmg
shasum -a 256 blender-5.1.2-macos-arm64.dmg      # 与官网 blender-5.1.2.sha256 对齐
hdiutil attach -nobrowse -readonly blender-5.1.2-macos-arm64.dmg
ditto /Volumes/Blender/Blender.app /Applications/Blender.app
hdiutil detach /Volumes/Blender
/Applications/Blender.app/Contents/MacOS/blender --version   # Blender 5.1.2
```

`BLENDER_PATH` 指到 `.../Contents/MacOS` 这一层（目录里那个可执行文件在 macOS 上叫 `Blender`，
大小写不敏感所以 `blender` 也能跑）。

**路线二：没有 Modal token，用自己那台 GPU 机器 [实测]**。`reconstruct` 只要求一个能跑
TRELLIS.2 的解释器，`TRELLIS_PYTHON` 指过去即可。这台 Mac 上没有 NVIDIA GPU，于是把计算放到
spark（DGX Spark / GB10，aarch64 + CUDA 13 + torch 2.14）上，Mac 只负责发图收 GLB：

```dotenv
TRELLIS_PYTHON=/Users/lilin/game/LiteReality-Agent/scripts/remote/trellis_spark.sh
```

`scripts/remote/trellis_spark.sh` 假冒「python」，把 `LocalTrellisService` 的那串参数里的参考图
目录打包走 ssh 送过去，在 spark 的 `trellis2` conda 环境里跑 `spark_trellis_batch.py`（一次加载
4B pipeline，多图批量），再把 `<asset_id>.glb` 收回来。实测：pipeline 加载 75–100 s，单物体
80–150 s（230 万面 → 5 万面，约 1 MB 的 GLB），9 个物体大约 12–15 分钟一轮。

```bash
uv run litereality setup           # 只有走 Modal 才需要
SANITY_DEEP=1 uv run python sanity.py   # 端到端自检
```

智能体侧：`codex`（默认做 authoring / materials / QC）和 `claude`（reconstruction 推理）
必须是**已登录**的 CLI，在 PATH 上。

## 6. 跑：一把过还是分段过

**一把过**（六个阶段，含 simulate）：

```bash
uv run litereality run ~/scans/living-room
```

**只跑到种子房**（先确认扫描解析对不对，再花作者的钱）：

```bash
uv run litereality run ~/scans/living-room --through seed
```

**只做作者阶段**（种子房已经在了）：

```bash
uv run litereality stage author run/living-room --force --polish --live
```

`--polish` = 物体精修 + 材质；模型驱动的质量复核是另一个开关 `--quality-pass`，因为它是最长的
一段，而且下游没人读它的输出。`--live` 会开一个浏览器实时看房间被搭起来 + 智能体的动作轨迹，
第一轮 authoring 就能用（它在房间还不存在时也能启动）。

**续跑与强制。** 状态在 `run/<room>/.litereality/pipeline.json`。某一段结果不满意时：

```bash
uv run litereality stage author run/living-room --force   # 只失效 author 及其之后
uv run litereality stage simulate run/living-room --shake # 只重导出物理场景并做抖动测量
```

**最省的一条路**：不要材质、不要杂物，只要一个能进仿真器的房间——

```bash
uv run litereality stage simulate run/living-room --from-seed
# -> run/<room>/mujoco_seed/scene.xml
```

## 7. 每段怎么确认真的成了

| 想确认 | 看这里 | 命令 |
|---|---|---|
| 扫描被正确解析 | `scene_init/obj_stage/object_init/input/scene_data/<room>/{walls,objects,wall_holes,floor}.pkl` | `uv run python scripts/capture/scan_doctor.py ~/scans/<room>` |
| 物体认全了、框合并了 | `object_init/object_init_summary.json` | `uv run litereality scene inspect run/<room>` |
| 物体真的生成了 | `obj_stage/reconstructed_objs/*.glb` | 打开 GLB 或看 `traces/` |
| 种子房 | `scene_init/scene_stage/room_init/room/Room.py` | `uv run litereality stage seed run/<room> --force` |
| 作者房 | `realism_authoring/room/Room.py` + `room_preview/Room.glb` | `uv run litereality live run/<room>`（边改边看）；`view` 要等 publish 之后 |
| 物理场景 | `realism_authoring/mujoco/scene.xml` | `uv run litereality stage simulate run/<room> --shake` |
| 整体交付 | `scene.json` 里列的全部路径 | `uv run litereality view run/<room>` + `scene inspect run/<room>` |

最终交付物（`run/<room>/`）：

- `room_preview/Room.glb` — 材质烘焙、动画片段完整，给 Blender / Unity / Unreal / 网页
- `room_preview/Room.blend` — 同一个房间的 Blender 工程
- `room/` — `Room.py`（整个房间的定义，可手改再 publish）
- `realism_authoring/mujoco/scene.xml` — MuJoCo 场景：每个物体是独立 body，带质量、惯量、
  摩擦、碰撞体和关节

## 7.5 第一轮实测：office_room（没有图像 key，走 spark）[实测]

一条真跑下去的时间线和结果，用来对照你的第一轮：

| 阶段 | 结果 | 说明 |
|---|---|---|
| `ingest` | ✓ 185.8 s | 9 个物体、2 个门窗开口、5 把椅子聚成 2 组；参考图 **0/4 生成成功**，全部退回证据拼图 |
| `reconstruct` | ✗ 360.8 s（TRELLIS 2/2 成功） | spark 批量生成 2 个 GLB（Table0 1.9 MB / Table1 1.0 MB）；两个门窗开口没有参考图 → 0 个建成 → 阶段判定「incomplete」 |
| `seed` | ✓ 99.9 s | `Room.py` + `Room.blend` + `Room.glb` 16.6 MB，SHELL 采纳 7 个物体框（2 个与扫描有出入） |
| MuJoCo 导出 | ✓ | 直接调 `python -m litereality_agent.room_ops.export.mujoco_scene` → `scene.xml` 22.9 KB：16 个结构 body、48 个 collider、`loads_clean: true`、无初始穿插；1000 步（2 ms）后速度 5e-21，稳 |

两个必须知道的坑：

1. **`simulate` 即使带 `--from-seed` 也要求先跑 `publish`**（`Stage` 的前置条件写死了 `("publish",)`），
   而 `publish` 又要 `author`。只想从种子房直接拿物理场景时，用文档里那条「直接调模块」的命令，
   不要绕 pipeline。
2. **没有 `OPENAI_API_KEY` 时，TRELLIS 吃的是证据拼图**（一张大裁图 + 三张小的 + 黑边），
   生成的网格会是看不出形状的薄片。链能通，物体不能看。这张图就是证据：
   `run/<room>/scene_init/obj_stage/object_init/object_refs/<room>/Table0/reference_1024.png`。

## 8. 国内网络：先把索引换掉 [实测]

这台机器直连 PyPI（Fastly）只有 **~105 KB/s**，清华镜像 **~6 MB/s**（同一个 wheel 实测）。
这个仓库要拉 ~330 MB（open3d 98 MB、claude-agent-sdk 62 MB、opencv 44 MB、mujoco 17 MB…），
直连要等一小时以上。

坑有两层：`uv.lock` 里 254 个包写死了 `registry = "https://pypi.org/simple"`，**另有 1771 个
wheel/sdist 直接写死了 `https://files.pythonhosted.org/...` 的完整 URL**。所以只设
`UV_DEFAULT_INDEX` 没用，`--frozen` 会照着锁文件里的 URL 一个个去 Fastly 拉——我第一轮就是这样
在 0.2 MB/s 上耗了二十多分钟。

两处一起改（`--frozen` 的哈希校验照样过，因为镜像上的文件与 PyPI 同哈希），装完恢复：

```bash
sed -i '' 's|https://pypi.org/simple|https://pypi.tuna.tsinghua.edu.cn/simple|g' uv.lock
sed -i '' 's|https://files.pythonhosted.org|https://pypi.tuna.tsinghua.edu.cn|g' uv.lock
UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple uv sync --frozen --extra modal --group dev
git checkout uv.lock          # 装完恢复，保持仓库干净
```

改完之后实测 1 分钟出头装完（1.1 GB、297 个包）。

## 9. 出问题怎么查

| 现象 | 原因 | 处理 |
|---|---|---|
| `Missing room.usdz under …` | 导出里没有 RoomPlan 结果（扫描没「锁定」房间就退出了） | 重扫，等 RoomPlan 把房间识别完再结束 |
| `no readable frame_*.jpg` / `depth_*.png` | 导出不完整，或手动删过帧 | 重新导出，别动里面的文件 |
| `pointcloud.pcd is DATA binary_compressed` | 某些点云工具默认 LZF 压缩 | 重新导出 `ascii` / `binary`；或删掉 pcd 让 ingest 用深度反投影 |
| `Scan not found: …` | 路径错了 / `LR_SCANS_DIR` 没设 | 传**绝对路径**给 CLI，或先设 `LR_SCANS_DIR` |
| 日志里一串 `[error_fallback] object Xxx` | 没填图像 key | 不致命：ingest 会继续，用裁图当参考图，物体更糙。要效果就填 key 再 `stage ingest <scan> --force` |
| Modal 报认证失败 | 没 `uv run litereality setup` 或 token 过期 | 重新 `uv run litereality setup` |
| Blender 找不到 / 版本不对 | `BLENDER_PATH` 指到了二进制而不是目录 | 指到 `.../Blender.app/Contents/MacOS`（需要 Blender 5.x） |
| authoring 起不来 | `codex`/`claude` 没登录，或 PATH 里没有 | 先手动跑一次它们完成登录 |
| `uv sync` 卡在 Downloading | PyPI 直连被限速 | 见第 8 节 |

## 10. 成本与时间

- 参考图生成：**整场 < $1**（官方 README 的数）。
- `reconstruct`：Modal 免费额度覆盖；本地跑需要 ≥24 GB NVIDIA GPU。
- `author` / `materials` / `quality`：走你已登录的 `codex` / `claude` 订阅，不按 token 计费；
  单次会话默认 300 步（`--author-steps` 可调）、墙钟上限 `LR_CODEX_SESSION_SECONDS=1800`。
- 时间上的经验：`ingest` + `reconstruct` 是分钟级，`author` 是长尾（它要读扫描、量表面、
  反复渲染对比），`simulate` 是分钟级。先用 `--through seed` 把前半段跑通，再上 authoring。

## 11. 这台 Mac 的最终体检结论

**[实测]** 2026-12-02，跑完整条链之后的真实状态：

| 项 | 状态 | 说明 |
|---|---|---|
| `uv` 0.10.0 | ✅ | 国内网络要换索引（第 8 节） |
| 项目环境 | ✅ | 297 个包 / 1.1 GB；`pytest` 766 passed |
| Blender 5.1.2 | ✅ | `/Applications/Blender.app`；`sanity.py` 通过；`/opt/homebrew/bin/blender` 用 **exec 包装脚本**（符号链接会破坏资源解析） |
| 扫描解析 | ✅ | 示例扫描：59 帧、9 墙 / 7 物体 / 2 开口 |
| 参考图 | ✅ **零成本** | Mac 上 ComfyUI + Qwen-Image-Edit GGUF Q4 + Lightning 4 步 = **165 s/张、$0** |
| 3D 重建 | ✅ | spark TRELLIS.2 + `o_voxel` 后处理 = **200 s/件**，真形状、带 UV |
| 房间装配 / 仿真 | ✅ | `validate` pass；MuJoCo 16 结构 + 5 自由椅子 + 1 铰链门 + 94 collider |
| 智能体 | ✅ `dsh` | 新写 harness（deepseek-flash）；claude 网关死、codex 要 API key |
| 视觉验收 | ⚠️ 4/10 | 结构/材质对，薄板家具表面伪影未解（12.4） |

**结论：`OPENAI_API_KEY` 和 Modal 都不再是必需品。** 参考图跑在 Mac（本地模型），
3D 跑在 spark（独占 GPU），智能体跑 `dsh`，整条链成本为零。

**剩下的两件事**（都不是阻塞）：
1. 薄板家具（桌子）的表面麻点 → 正解是走 procedural（12.5），但我们那两次都卡在交付缺口（12.8）；
2. `acceptance.json` 的 fingerprint 过期问题 → 需要重跑 `acceptance.finish(rounds=0)`。

## 12. 这一轮从零跑到 end-to-end 的完整记录 [实测]

从一份示例扫描跑出一个能进 MuJoCo 的房间，中间踩的每一个坑都记在这里，按发现顺序。

### 12.1 结论先说

| 环节 | 结论 |
|---|---|
| 参考图 | **本地 Qwen-Image-Edit + ComfyUI，$0**，Mac 上 165 s/张（GGUF Q4 + Lightning 4 步） |
| 3D 重建 | TRELLIS.2 在 spark 上跑，**关键不是采样而是后处理**（见 12.2） |
| 房间装配 | 结构/支撑/穿插都能过 `validate` |
| 智能体 | 新写 `dsh` harness（deepseek-flash），造物 + authoring 都能跑 |
| 外观 | 结构对、材质对；**薄板家具的表面伪影没解**（见 12.4），正解是改走参数化（12.5） |

### 12.2 最大的坑：漏了 `o_voxel` 后处理

第一版的 spark driver 拿到 `pipe.run(image)[0]` 后，用 trimesh 做 quadric 简化 + 最近邻搬顶点色。
结果：椅子是**揉皱的薄片**（1 MB，无 UV）。关掉简化、保留 934 万面原始网格，**依然是薄片**。

对照上游 `models/trellis/inference.py` 发现我们漏了两步：

1. **黑底抠 alpha**（上游用一个 no-op RMBG：`rgb > 12` 即前景）——黑椅子在黑底上没有剪影，模型只能瞎猜；
2. **`o_voxel.postprocess.to_glb`**——体素重网格（`remesh=True` 补洞去浮片）+ 烘焙 4096 贴图 + 抽到目标面数。
   我们那版完全跳过了它。

补上之后同一张参考图：**230 万面 → 49k 面、31 MB、带 UVMap、真椅子**（靠背+坐垫+五爪+脚轮）。
这段改在 `scripts/remote/spark_trellis_batch.py` 的 `_keyed_rgba()` / `run_one()`。

### 12.3 Mac 上跑 ComfyUI：可行，但要 GGUF

M4 Pro / 64 GB。Qwen-Image-Edit 2511 是 20B：

| 权重格式 | 结论 |
|---|---|
| bf16 | ~40 GB 权重，不够 |
| fp8（spark 上那个） | **MPS 没有 fp8 算子**，会退回 fp16，等于 bf16 |
| **GGUF Q4_K_M（12.8 GB）** | ✅ 可行 |

实测（ModelScope 下载，10.4 MB/s）：

| 配置 | 单张 |
|---|---|
| 20 步，cfg 3.0 | **1485 s（24.7 min）** |
| **4 步 + Lightning LoRA，cfg 1.0** | **165.5 s（2.75 min）**，画质无可辨差异 |

`.env` 里 `LR_COMFY_URL=http://127.0.0.1:8189` + GGUF/LoRA 文件名 + `LR_COMFY_STEPS=4` / `LR_COMFY_CFG=1.0`。
`comfy_backend.build_graph()` 按扩展名自动选 `UnetLoaderGGUF` / `CLIPLoaderGGUF`。

### 12.4 没解决的：薄板家具的表面麻点

去掉烘培贴图后，桌面仍有深色斑点。**五个对照实验全部排除**：

| 实验 | 结果 |
|---|---|
| 剥离烘培贴图（28 MB → 3 MB） | 斑点仍在 |
| `remesh_project=0.9` + 纹理 2048 | 仍在 |
| 纯色材质 / 重算法线 / 平滑着色 | 仍在 |
| 补 386 条开放边 | 仍在 |
| 面数 50k → 150k | **变密而非消失** |

结论：TRELLIS 隐式面重网格在 **2–3 cm 厚的壳**上会自我折叠，产生共面层 → z-fighting 麻点，
与分辨率无关。**纹理、法线、洞、面数都不是成因。**

### 12.5 正解：薄板家具本来就该走 procedural

仓库自己的路由规则写着（`classify_complexity.py`）：

> "rectangular tables, desks, cabinets, shelves … Procedural wins here: exact dimensions,
> clean topology, editable, lightweight."

我们这轮的桌子走了 trellis，是因为**最开始的 `classify` 步骤挂了**（claude 网关死掉），
`route` 全部默认成 trellis。参数化桌子是 box + revolve，桌面是完美平面，不会有这种伪影，
GLB 只有几十 KB。

### 12.6 智能体：三种 harness 的现实

| harness | 怎么跑 | 这台机器上 |
|---|---|---|
| `claude` | 进程内 SDK | ❌ `~/.claude/settings.json` 指向的本地网关 `10.8.0.3:8080` 已死 → 调用空等 |
| `codex` | `codex exec` | ❌ 拒绝订阅登录：「API key login is required」 |
| **`dsh`** | `dsh headless --json` | ✅ 新写（`agent/providers/dsh.py`），deepseek-flash |

`dsh` 的两个关键点：

1. **profile 要带 Blender 插件**：`dsh --profile lr --from-default-profile headless` +
   `dsh plugin --profile lr add dsh-blender` + `dsh plugin --profile lr add dsh-robotics`；
   provider 默认用 `lr`（`$LR_DSH_PROFILE` 可覆盖）。这样会话里有 `blender_status`、
   `blender_python`、`blender_render`、**`read_image`**、23 个 helper，以及 MuJoCo 校验工具。
2. **`read_image` 就是 critic 的"眼睛"**：实测 headless 会话会自己裁剪放大局部再看图，
   然后准确描述出"办公室转椅、五爪底座"。

### 12.7 authoring 实测：222 步 / 33 分钟

```
provider=dsh · model=deepseek-flash · 222 步（预算 300，自己停的）
Bash 192 · read_image 27 · Read 2 · Write 1 · 1977 s
Room.py: 65 KB → 115 KB · 92 个物体
```

它自己那套闸门 **GATE PASS**（92 物体、73 个支撑声明、0 支撑告警、0 穿插）。

管道的**独立**验收（`acceptance.assess`）给了 **4/10、13 条问题**，`all_objects_reviewed: false`：

- 一半是贴图问题（桌/椅表面斑块）→ 见 12.4
- 物体复用错（4 把椅子共用一个网格、桌上多了一台显示器、保温杯渲染成黑球）
- 结构件不到位的（吊顶格栅、货架墙轨、壁挂空调缺失）

**教训**：`assess()` 在会话中途评估一次就写进 `author_acceptance.json`，而会话之后还会继续改；
`is_accepted()` 会比对 fingerprint，所以那张记录会**过期**，`publish` 因此拒绝启动。
重新盖章要跑 `acceptance.finish(context, {"repair_rounds": 0})`。

### 12.7.1 refine_objects 也能跑在 dsh 上了

这一 pass 原本是"Claude-only"：它给会话挂一个**进程内** MCP 工具 `render_object`（每次调用现建，
闭包着这一轮的目标图和轮次计数器），Claude 直接在进程里用它，Codex 通过 stdio MCP
（`author/object_server.py`）用它，而 dsh 两种都没有。

改法不是移植 MCP，而是**把同一个渲染器包成命令**：`author/render_object_cli.py`

```bash
python -m litereality_agent.pipeline.realism_authoring.author.render_object_cli \
  --obj-dir <room>/Objects/Procedural/<Name> --blender <blender> --tag <Name> \
  --targets '["<frame>.jpg", …]' --results <dir>
# 打印 {"montage": "...", "note": "..."}；出错打印 {"error": "..."}
```

`refine_one()` 现在按 harness 选三种投递之一：

| harness | 投递方式 |
|---|---|
| claude | 进程内 MCP 工具（原样） |
| codex | stdio MCP（原样） |
| **dsh** | **prompt 里给出上面那条命令，让会话用 bash 调，再 `read_image` 看 montage** |

实测（Table0，dsh/deepseek-flash）：**89.5 秒、18 次工具调用**——`Read 2 / Bash 7 / read_image 4 /
Edit 5`，它自己跑命令渲染、看图、改了 5 处，代码 `+60/-43`。

它抓到的真问题值得记：扫描框给的是 `1.35 x 0.78 x 1.32`，参数化桌子按 1.32 m 建成了**吧台高度**；
它对着实拍帧判断"这是标准高度（~0.75 m）会议桌，不是吧台"，然后把高度改回去。**这正是 refine
这一 pass 存在的意义**——路由给它的是错的尺寸，只有看图才能发现。

### 12.7.2 椅子：一簇一个网格铺 N 个位置，是错的

`pack_assets.from_scan()` 原本把一簇椅子打包成**一个** asset，带 `represents_prims` 指向 N 个
RoomPlan 盒子。装配时同一个 GLB 被导入一次、按 N 个盒子各做一次 `_place_in_box`——**三轴独立缩放**，
于是 4 把椅子出来 4 个不同（而且都不对）的尺寸，评审看渲染只会说"同一把椅子复制了 5 次"。

改成**一个扫描实例一个 asset**，共用同一份网格：

```python
for target in members.get(name) or [name]:
    take(glb, target, entry(f"{target}.glb", [target], "chair", "static", "TRELLIS"))
```

重建后 manifest 变成 `Chair0..Chair4` 各一条（`Static: 5`），每把椅子有自己的位姿和拟合。
渲染里 5 把椅子终于各自落在自己的盒子里、围在桌边（颜色仍是白的——seed 房间没有材质，
那是 authoring 的 materials pass 的活）。

**仍未解决的**：网格类型还是错的（参考图给的是五星脚轮任务椅，实拍是 sled 金属框会议椅），
所以形状对、类型不对。修法是重新生成两个椅簇的参考图（提示词明确 sled-frame），或者把椅子也
判给 procedural。

### 12.7.3 椅子为什么会做成五星脚轮

`category_specs["chair"]` 里写的是：

> "the EXACT base: 4 legs / sled / cantilever / **5-star caster base** / pedestal … An office chair:
> the seat assembly is a PRISMATIC vertical gas-lift … casters optional."

生成 `ChairCluster1` 的那次会话挑了"办公椅"，于是出来五星脚轮底座；而实拍是 **sled 管框会议椅**。
两个簇的配方因此不一致：`ChairCluster0` 恰好是 sled 壳椅，`ChairCluster1` 是脚轮任务椅。

修法（本轮）：`refine` 对着实拍跑一轮（两把各 12–15 次调用），再把 `Chair0` 那份 sled 配方复用到
`Chair1..4`——房间逐实例拟合，所以共用一份配方不会重现"一个网格拉伸四次"的问题。

**教训**：spec 里列举的"几种可能"会被模型当成"默认选最复杂的那个"；给具体物体时应把
`primitive_plan` 写死（这次 `routing_manifest` 里写了 `seat slab, backrest slab, tube legs/frame`，
但那次生成用的是更早的早先路由记录）。

### 12.8 交付缺口（两次踩到）

门窗、桌子的 procedural 构建都报同一句 `QC failed: exists:<name>.glb`——agent 把成果建在
`.work/<name>/`，没复制到 `--out/<name>/`。`generate.py` 的 `verify()` 只认输出目录。
建议的兜底（约 15 行）：verify 失败时从 `.work/<name>/` 捞回 `<name>.glb` + `object.py` 再验一次。

### 12.9 一台 GPU 别同时跑两件事

spark（GB10 / 128 GB 统一内存）上同时开着 sglang（52.7 GB）、sam3（5.3 GB）、pi05_vla（6.8 GB）、
ComfyUI（最多 20 GB），TRELLIS 直接 `CUDA error: out of memory`。参考图搬到 Mac 之后，
spark 只跑 TRELLIS，整块卡独占，三张资产一批跑完无压力。

### 12.10 当前可复现的最短路径

```bash
# 参考图（Mac，一次性起服务）
cd ~/comfy-mac/ComfyUI && .venv/bin/python main.py --port 8189 &

# 资产（spark，独占时最快）
./scripts/remote/trellis_spark.sh src/litereality_agent/models/trellis/inference.py \
  -i <refs> -o <out> --decimation 50000 --texture-size 2048 --parallel 1

# 房间 + 仿真（本地）
uv run litereality run ~/scans/<room> --from seed --through seed --force seed
uv run python -m litereality_agent.room_ops.compile.build_from_room --room <room dir>
uv run python -m litereality_agent.room_ops.export.mujoco_scene --room <room dir> --out <out>
```

## 13. 怎么看这个房间

三种方式，从"最快看一眼"到"走进去"：

### 13.1 浏览器里的房间（推荐，零依赖）

```bash
uv run litereality view run/office_room            # 默认 http://127.0.0.1:8xxx
uv run litereality view run/office_room --no-open --port 8400
```

它把 `room_preview/Room.glb`（房间 + 全部相机）喂给一个 three.js 页面：可以环绕、缩放、切换扫描
相机视角。**改完 `Room.py` 要先重建预览**，否则看到的是上一版：

```bash
uv run python -m litereality_agent.room_ops.compile.build_from_room \
  --room run/office_room/realism_authoring/room --regenerate
```

### 13.2 MuJoCo Studio（看物理场景、可交互）

```bash
# 用 dsh 的 robotics 插件（如果有），或者直接
uv run python -m litereality_agent.room_ops.export.mujoco_scene \
  --room run/office_room/realism_authoring/room --out run/office_room/mujoco --reuse-meshes
```

然后把 `run/office_room/mujoco/scene.xml` 交给 MuJoCo Studio（WASM + WebGL2，浏览器里跑，可拖动、
可看碰撞体）。`run/office_room/mujoco/` 里是 `scene.xml` + `meshes/` + `export_report.json`。

### 13.3 渲染对比（看"像不像"）

```bash
uv run python -m litereality_agent.room_ops.rendering.room_render.render_vs_capture \
  --scan ~/scans/office_room --room run/office_room/realism_authoring/room \
  --out /tmp/compare --frames 10,23,35,58
```

每张图都是 **render | 实拍** 同机位并排，外加一段交替播放的 mp4。这是判断"重建得对不对"的唯一
客观依据——`render` 工具本身永远成对输出，就是为了逼你对照。

## 14. Forma：给 Agent 用的建模内核（实测）

[Forma](https://github.com/wrong-nebula/forma) 是纯 Rust 的 B-rep 建模引擎（1.7 MB 原生 / 0.8 MB WASM，
MIT 声明为 GPL-3.0-or-later，需自行确认），用声明式 `Forma-Pipe` 写零件，导出 GLB/STEP/3MF/SVG。

**它替换的是"家具怎么造"，不是"房间怎么装"。** 房间装配、EEVEE 对比渲染、贴图烘焙、MJCF 导出
仍然必须是 Blender。

### 14.1 接进管道的形状

`build_from_room.run_object_py()` 现在先看 `Objects/Procedural/<Name>/recipe.forma`：

```python
if recipe.is_file() and (forma := find_forma()):
    run_recipe_forma(...)      # forma eval --strict --scene --out <name>.glb
else:
    run object.py              # 原来的 Blender 路径
```

`LR_FORMA` 指原生二进制（`cargo build --release`，2.26 MB，**实测 0.01 s/件**），否则退回
`npx -y forma-3d`（同引擎，Node 启动 ~2.6 s）。两者**输出字节完全一致**（sha256 相同），
所以"快"不带任何质量折衷。
**契约不变**：产出 `<name>.glb`，`manifest.json`、`Room.glb`、CoACD、MJCF 全都不用改。

### 14.2 实测对比（office_room 的桌子与椅子）

| 指标 | Blender `object.py` | **Forma `recipe.forma`** |
|---|---|---|
| 桌子代码 | 27.8 KB / ~600 行 | **13 行** |
| 桌子 GLB | 2,790 KB（含贴图） | **24 KB** |
| 桌子三角面 | 1,700 | **268** |
| 桌子构建 | 0.49 s | **0.01 s（原生二进制）** / 2.64 s（含 npx） |
| 椅壳形态 | 圆角软包 + 布料贴图 | loft 收腰 + subsurf，形状接近，**无贴图** |
| 房间 `Room.glb` | 7.8 MB | **5.0 MB** |
| MuJoCo | 正常 | **正常**（CoACD 把桌子分成 3 个凸壳） |

### 14.3 四个必须知道的坑

1. **`--scene` 会导出所有具名部件**——辅助体必须加 `_` 前缀（`_seat`、`_back`），否则同一份几何在
   场景里出现两次（渲染出"裙边"、z-fighting）。
2. **`color=` 是线性 RGB**（glTF 约定）——深炭灰要写 `0.021`；写 `0.13` 渲出来是中灰
   （`sRGB(0.13)≈0.40`）。
3. **`bevel(segs≥2)` 只支持 prism/rim 边**，其他会静默降级成一段倒角 → 圆角靠 `subsurf`。
4. **相切管件的并集必然非流形**（`WT=false`）→ 框体保留为独立部件，不要 `add()` 焊接。

### 14.4 分工结论

| 部件 | 用谁 |
|---|---|
| 桌板、柜体、门扇、窗框、管框 | **Forma**（CAD 形状，十几行、毫秒级、水密） |
| 软包靠背/座垫（曲面 + 布料贴图） | **Blender**（subsurf + `textures.json` 贴图管线） |
| 场景装配 / 相机 / 对比渲染 / MJCF | **Blender**（Forma 不提供） |

