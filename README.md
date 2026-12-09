# 云图归航 · NC Harbor

**云图计划（国服）本地服务端**

一套运行在本机的离线服务端，让《云图计划》国服客户端不依赖官方服务器也能继续体验单人内容。  
包含配置表与协议快照、账号存档、Web 管理面板和可导出的部署级快照，开箱即用。

> 本项目仅用于个人离线研究与内容留存，不提供任何官方服务，也不涉及官服账号数据。

---

## 它能做什么

- **离线游玩**：本地 DNS + 网关 + 游戏服务端，客户端无需连接官服即可登录。
- **单人内容**：角色养成、皮肤、剧情、任务、活动、探索、工厂与每日副本。
- **账号管理**：Web 面板建号、切号、查看状态与操作账本；账号之间进度隔离。
- **存档可靠**：操作落盘、变更可追溯，重登后进度与解锁保持。
- **开箱即用**：所需配置表与协议定义随包提供，不需要额外解包工具。
- **自动适配**：运行时自动探测本机网卡、端口与在线设备，不绑定某一台机器或模拟器实例。

---

## 环境要求

- Windows（提供 `.bat` 脚本）或 Linux / macOS（提供 `.sh` 脚本）
- Python 3.13
- Android 模拟器或真机（实际游玩时需要）
- 真机联调才需要 root 与 frida-server（二进制随包提供，见下文）；仅启动服务端不需要

> 目前仅在 Windows + 雷电模拟器环境下完成实测，其他平台请自行验证。

---

## 安装与启动

最简单的方式是直接运行一键脚本，它会同时拉起离线网关和 Web 面板：

```bat
setup.bat   :: 首次部署：安装依赖，并在本机生成网关 CA / 服务器证书
run.bat     :: 启动离线网关 + Web 面板
:: Linux / macOS 对应 ./setup.sh 与 ./run.sh
```

也可以按需分步操作：

```bash
pip install -r requirements.txt     # 安装依赖
python nc.py link offline           # 切到离线网络
python nc.py serve start            # 启动服务端
python nc.py panel                  # 打开管理面板
```

面板默认地址：`http://localhost:8090`（可用 `NC_PANEL_PORT` 覆盖端口）。

网关证书不随包分发，首次部署时在本机生成；每次启动服务端都会把当前 CA 重新推送到设备并挂载，避免换机或重新签发后设备仍信任旧证书。

### 设备端 frida-server（真机联调时部署）

仓库自带与 `requirements.txt` 中 `frida==17.22.2` 同版本的设备端二进制，按架构放在 `gateway/frida/`：

| 文件 | 适用设备 |
| --- | --- |
| `frida-server-17.22.2-android-x86_64.xz` | 雷电等 x86_64 模拟器 |
| `frida-server-17.22.2-android-arm64.xz` | arm64-v8a 真机 / ARM 模拟器 |

**推荐**：运行 `python nc.py provision fix`，它会自动探测设备 ABI、解压对应包、推送并探活。下面是等效的手动步骤（设备需已 root、ADB 已连接）：

```bash
adb shell getprop ro.product.cpu.abi
python -c "import lzma,sys; open(sys.argv[2],'wb').write(lzma.open(sys.argv[1],'rb').read())" gateway/frida/frida-server-17.22.2-android-x86_64.xz frida-server
adb push frida-server /data/local/tmp/frida-server
adb shell "chmod 755 /data/local/tmp/frida-server"
```

把上面文件名换成设备对应架构即可。启动服务端时会自动检测并拉起 `/data/local/tmp/frida-server`，无需手动启动。仅运行服务端和面板、不接真机时跳过本节。

设备端与电脑端 frida 必须同大版本：若升级 `requirements.txt` 里的 frida，需同步替换这里的二进制（从 frida 官方发布页按 `frida-server-<版本>-android-<架构>.xz` 取用）。其他架构（arm32 / x86）也按同一命名规则下载。

常用命令：

```bash
python nc.py --list          # 全部可用命令
python nc.py serve status    # 服务端状态
python nc.py link status     # 网络状态
python nc.py doctor          # 综合体检
```

> 请始终通过 `nc.py` 操作服务与网络，不要单独启动服务端进程，否则可能丢失必要的网络劫持参数。

### 新机部署体检

 clone 到一台全新机器后，先体检再启动：

```bash
python nc.py provision check --skip-device   # 只体检 PC 侧，不接设备也能跑
python nc.py provision check                 # 含设备侧（frida-server / 网络）
python nc.py provision fix                   # 自动修复并部署（素材取激活快照）
python nc.py provision fix --source-root <快照目录>  # 指定素材源
```

体检串起：Python 版本 → 依赖 → 网关证书 → 配置表快照 → 门禁 → 随包 APK → 随包资源 → frida-server（按 ABI） → 离线网络 → 首启账号，每步给出明确判据；`--skip-device` 跳过设备侧四步（APK / 资源 / frida / 网络）。APK/资源素材的真相源是激活快照内 `client/`、`resources/`（`--source-root` 可指定快照目录或导出包解压目录），没有激活快照或快照不含 L6/L7 时按「使用设备现有版本」处理，不会误报阻塞。全部就绪后运行 `run.bat` / `run.sh`。

### 部署级快照与回退

快照的目标不是「备份几个配置」，而是**拿这一份包到新机器能从零部署**。默认固化以下九层，统一写入 manifest、逐文件 sha256 校验：

| 层 | 内容 | 来源 |
| --- | --- | --- |
| L0 | 账号存档 | `server/state/saves/` |
| L1 | 配置表 / 真值数据 | `server/data/` |
| L2 | 协议形状 + 客户端 Lua 补丁 | `server/frame_format.json`、`gateway/lua/` |
| L3 | 服务端配置（脱敏） | `server/config.json` |
| L4 | 设备端 frida-server | `gateway/frida/` |
| L5 | 运行代码 / 入口 / Web 面板 | Git 已跟踪成品（无 `.git` 时按白名单扫描） |
| L6 | 客户端安装包 APK | 设备 `pm path` 拉取，直接落快照内 `client/` |
| L7 | 客户端资源包 + `version.txt` | 设备包外 `files/` 拉取，直接落快照内 `resources/`；排除 `Cache/`、`save_data/`、`tombstone_*` |
| L8 | 设备侧 SDK 登录态缓存 | 设备 `/data/data/<pkg>/{shared_prefs,files,databases}` 打 tar，落快照内 `auth/`；换机免重登 |

```bash
python nc.py freeze create --note "更新前最后一个可玩组合"  # 固化当前状态（固化前跑门禁）
python nc.py freeze list                                    # 列出快照
python nc.py freeze verify <name>                           # 校验快照 sha256
python nc.py freeze restore <name> --yes                    # 整组回退
```

- 快照落在 `freeze/`（不入库）；L6/L7 固化需要设备在线，约 15 GiB，**直接拉进快照，无中转缓存**。无设备时可用 `--layers L0,L1,L2,L3,L4,L5` 做轻量快照。
- 快照内 `client/` 与 `resources/` 是设备素材的**唯一真相源**（对齐奇点时代的 `source_paths` 模式）：固化、回退、导出、部署都读它，磁盘上不再有第二份 18 GiB 副本。每次固化都是设备当前版本，无需「强制刷新」开关。
- 一份完整快照约 17 GiB（资源约 15.4 GiB + APK 约 2 GiB），也是本机唯一一份素材。
- **只增不改**：快照永不覆盖；回退前会自动固化当前状态作为撤销点（`auto-before-restore-*`，自动排除 L6/L7 大件素材）。
- **移走不删除**：被替换的目录改名 `*.replaced-<stamp>` 保留，确认无误后 `python nc.py freeze clean` 清理。
- L3 配置里的账号 ID 在固化时脱敏，回退时保留本机当前账号，不把别人的存档带过去。
- 回退后按提示运行 `python nc.py provision fix`（把 APK/资源/frida 部署到设备）并重开游戏。

**一键部署到设备**（换模拟器 / 换机后最快恢复路径）：以快照为唯一素材源，直接把 APK/资源/frida 推送到当前在线设备并切离线网络，**无中转缓存、零复制**：

```bash
python nc.py provision --fix                          # 素材取激活快照，直推设备
python nc.py provision --fix --source-root <快照目录>  # 指定素材源
```

面板里更直接：「运营 > 版本固化」→「一键部署到设备」→「从激活快照部署」，或快照表每行的「部署到设备」。点击即执行（部署是只读推送，不改 PC 上的代码/存档，无需回退/删除那套双确认），异步逐条显示每步结果（素材源 → adb 通道门禁 → 装 APK → 推资源 → **登录态** → frida → 网络）。快照不含 L6/L7 时会直接拒绝，不会用假素材凑数。

**登录态缓存（L8）**：换模拟器/换机后 SDK 本地登录态丢失会弹手机号页，且模拟器无 SIM 卡、一键登录必然失败——所以登录态必须随快照走。固化时 `force-stop` 游戏后把设备私有目录的 `shared_prefs` / `files` / `databases` 打成 tar（缺 `databases` 会导致还原后仍弹登录页）；一键部署时推回设备、按实际 uid:gid `chown` + `restorecon`。老快照没有 L8 不阻塞部署（仅提示换机需手登一次）。

**部署前只做轻量预检**（manifest + 素材目录齐全，秒级），不重算 18 GB 的逐文件 sha256——部署是只读操作，完整校验留给 `freeze verify` 和导出。

**推送链路的关键处理**（对齐碧蓝航线 / 奇点时代，避免大流卡死）：

- **APK 安装走 push + pm install**，不用 `adb install -r` 直装。老 adb（1.0.26）直装 2 GB 包会报 `could not allocate buffer`；改为先 push 到设备 `/data/local/tmp/`，再 `pm install -r`，最后清理临时包。
- **资源推送分两种**：设备几乎为空时（首次部署）**整目录 push** 一次 adb 调用传完 16 GB，避免 3 万次逐文件往返；设备已有相当部分资源时（断点续传）按 size 比对，相同 size 跳过，只推缺失/变化的文件，单文件失败继续。
- **adb 通道门禁**：长任务启动前检查 client/server 版本是否匹配、设备是否唯一在线；版本混用（多版本 adb 共用 5037）或无/多设备会直接拒绝，避免中途卡死。若提示版本不匹配，请统一 PATH 里的 adb 版本。
- **网络切换不碰游戏补丁**：`provision --fix` 调 `nc.py link offline --no-patch`，只接回离线链路（三服 + DNAT）。Lua 补丁属于游戏启动后的动作（面板「重打补丁」/ `python nc.py serve patch` / `nc.py link offline --relaunch-game`）——部署阶段游戏还没启动，若走默认 `--patch` 会白等游戏进程 120 秒×2 而撞上 180 秒超时。

**面板入口**：打开 Web 面板 →「运营 > 版本固化」。勾选层、填备注后点「立即固化」，长任务在上方显示进度；固化页每 3 秒自动刷新快照表，长任务完成后无需手动切页。快照表支持校验、回退、部署到设备、导出、删除。回退与删除会先弹出 manifest 摘要（客户端版本、git commit、层、tree_sha256），需勾选核对并手动输入快照名，服务端独立复核这两项。

**导出部署包**：

```bash
python nc.py freeze export <name>                    # 含存档 / APK / 资源
python nc.py freeze export <name> --no-saves         # 排除个人存档
python nc.py freeze export <name> --no-client --no-resources  # 纯服务端轻量包
```

导出的 zip 落在 `deploy/exports/`，解压后是 `NC-Harbor/` 目录，内含 `DEPLOY.txt` 与 `manifest.json`。新机按 `DEPLOY.txt` 执行 `setup` → `provision fix` → `run` 即可；包内已有 APK 与资源时，`provision fix` 会自动安装/推送。

**版本锁**：把当前激活快照记为基线，防止误改配置表 / 协议 / 数据。

```bash
python nc.py freeze lock --on     # 锁定当前激活快照
python nc.py freeze guard         # 检查是否偏离基线
python nc.py freeze lock --off    # 解锁
```

- 锁状态存 `freeze/_lock.json`（不入库）；只比对 L1/L2/L3/L5 四个核心层，正常游玩改存档不会误报。
- 锁定后不允许跨客户端版本回退；确需跨版本时 `freeze restore <name> --force`。面板页也有开关与偏离提示。

**差异与导出**：

```bash
python nc.py freeze diff <name> current        # 快照 vs 当前工作区
python nc.py freeze diff <A> <B>               # 两份快照
```

---

## 目录结构

```text
nc.py / nc_bootstrap.py     统一入口与路径引导
project_manifest.json       模块与命令清单
run.* / setup.*             一键部署与启动脚本
server/                     服务端运行时、协议、状态与存档
gateway/                    DNS、网关、服务生命周期与客户端补丁
gateway/frida/              设备端 frida-server（按架构，随包提供）
tools/build/                配置表数据构建脚本
tools/ops/                  运维脚本（含 provision 部署、freeze 固化）与 Web 管理面板
deploy/exports/             导出的部署 zip（运行时生成，不入库）
freeze/                     部署级快照（运行时生成；内含 client/ APK 与 resources/ 资源，
                            是设备素材的唯一真相源，不入库）
```

包内不含运行日志、抓包、验收截图、固化快照等中间产物，这些内容会在运行时按需生成。

---

## 当前进度

| 状态  | 内容                                    |
| --- | ------------------------------------- |
| 可用  | 离线登录、存档、账号管理、角色养成、皮肤、剧情、任务、活动、探索、工厂与抽卡等主要单人链路 |
| 可用  | Web 面板、网络切换、日志与操作账本查看、一键体检           |
| 完善中 | 新号开局：资源、角色、功能与任务按官方新号数据逐步对齐           |
| 完善中 | 历史活动：官服已停更，部分历史活动数据暂无来源             |
| 完善中 | 冷启动后的完整真机回归                         |

---

## 已知限制

- 单机环境没有官方联机数据，排行榜、全服投票等依赖其他玩家的内容会以中性值展示。
- 战斗过程中的部分数值属于客户端本地演算，服务端不伪造这类数据。
- 客户端界面行为不由服务端控制，本包不通过全局注入强行修改。
- 网关 CA 与私钥在安装时本机生成，不随包分发；请勿把生成后的密钥对外分享。
- 随包不含任何真实账号、设备标识或个人信息。

## 许可与免责

本项目为个人研究与学习用途，不含官服账号数据。  
使用本项目需遵守所在地法律法规及游戏相关协议。作者不对使用本项目产生的任何后果负责。
