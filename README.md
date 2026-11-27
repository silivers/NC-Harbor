# 云图归航 · NC Harbor

**云图计划（国服）本地服务端**

一套运行在本机的离线服务端，让《云图计划》国服客户端不依赖官方服务器也能继续体验单人内容。  
包含配置表与协议快照、账号存档和 Web 管理面板，开箱即用。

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

先确认设备架构，再解压对应包并推送（设备需已 root、ADB 已连接）：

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
tools/ops/                  运维脚本与 Web 管理面板
```

包内不含运行日志、抓包、验收截图等中间产物，这些内容会在运行时按需生成。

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
