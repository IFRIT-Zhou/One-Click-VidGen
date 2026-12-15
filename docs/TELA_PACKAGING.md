# OCV · Windows Tela 制包与升级验收

版本基线：Tela 0.5.20，两个采样档共用七份权重。不要将 runtime、模型、差分文件、用户数据或 ZIP 提交 Git。下文命令从 OCV 根目录执行。制作本地候选不等于同意对外分发；先核对 Tela LICENSE 和第三方权重（含衍生差分）的分发与生产使用条件。保留许可声明。

## 旧版 Launcher

- 更新只发程序；老版保护 runtime、models 和用户项目。不要修改旧版保护规则来运送二进制。确保 Git 快照含 local_tela、tela_migration、tela_delta、tela_sources.json、model_sources.json、TelaMigration.vue、AI 接口、内置音色及完整 MCP 桥。不要单方面改启动器的固定指纹文件列表。
- 客户只用云端可跳过。旧模型扫描 models/comfyui、comfyui/engine/models、runtime/comfyui/models 及旧配置 model_directory。只匹配已知相对路径并核对完整文件。体积匹配是预估，正式复用需 SHA-256 通过。
- 请选择同一版程序和组件。离线 ZIP 内只有 optional_packages/tela；解压后在本地 Tela 模型指引中确认安装。保留旧目录，不覆盖现有目标。有冲突先手动检查，勿直接删除旧包。安装说明见 [模型安装指引](MODEL_INSTALL_GUIDE.md)。

## 独立组件 ZIP

带模型的组件包须保留随包的 NOTICE、MiniMax-H3-LICENSE.txt、TERMS.txt、CHANGES.txt 及 Apache-2.0.txt，另保留原生运行时声明。不能将源码更新渠道当成公开模型源。向用户提供模型或服务前先核实地区、用途、相关权重和转换版本的许可，确认接收者接受条款，并验证分发端的区域限制与举报处理。集群交接见 docs/cluster/Tela42_20261215/H3_REGION.md。用户可在「AI 助手 → MiniMax H3 使用条件」查阅和确认；这一操作不代表付费授权。

```powershell
runtime/python/python.exe tools/build_tela_components.py output/Tela-aiwood.zip --edition aiwood
runtime/python/python.exe tools/build_tela_components.py output/Tela-fast.zip --edition fast
runtime/python/python.exe tools/build_tela_components.py output/Tela-full.zip --edition full
runtime/python/python.exe tools/build_tela_components.py output/Tela-runtime.zip --edition runtime
```

- aiwood 需要标准旧版 34,038,894,550 字节主模型，另复用五个文件。维护者有旧模型可直接生成差分，也可用 `--patch <已校验差分路径>`。fast 复用 FP16 视频 VAE 和 FP32 音频 VAE。full 不依赖旧版。runtime 仅引擎和许可。不会覆盖已存在的输出。
- 在线分发请把 full 解压后的 optional_packages/tela 内容和 aiwood 的 ref2va-pruned-v1.delta 放入同一 HTTPS 目录，保持相对路径。先验证 Range 和全量 GET，再配置 OCV_TELA_BASE_URL。当前无默认线上源，不能承诺用户点击 Launcher 就自动下载。不要把地址指向 ZIP 或需网页登录的分享页。
- 换引擎版本时重新确认 DLL、assets 和许可清单，更新 tela_sources.json（大小、SHA-256）和 local_tela.py。换模型也要重新测七个散列与差分重建；不可只改名字。

## 新便携整合包

以已核准发布提交的**干净导出目录**为基础，例如 G:/stage/OCV，补齐便携 Python、Node、前后端依赖、FFmpeg、浏览器、字幕和 TTS 组件、证书包。首次使用 MCP 由用户执行 setup_ocv_mcp.ps1，不得复制开发机已登记的运行环境。不要把开发目录、个人 .env、项目、Cookie、插件私有设置或密钥放入发布目录。使用随发行提交核准的 Launcher 和已同步的版本指纹；开发分支指纹未更新时审计应当失败。

```powershell
runtime/python/python.exe tools/portable_release_audit.py G:/stage/OCV
runtime/python/python.exe tools/create_portable_archive.py G:/stage/OCV G:/stage/OCV-standard.zip --prefix OCV
```

默认包不带 Tela，配合独立 full 组件即可使用。轻便版审核和压缩均加 --without-local-tts。需要一体化版本时先在干净目录放好 runtime/tela、models/tela；两个命令**都加 --with-tela**，使用新的输出名，打包时只允许校验过的文件。不要与 --without-models 或 --without-local-video 混用。不要手工把 optional_packages 一起压进去。

放行前在空目录验证：新旧 Launcher 各一次；云端无模型正常启动；旧 aiwood 离线迁移及重复扫描；错误散列不落盘；两个本地档位就绪；人工配音、AI 只读连接与预算确认；无密钥、用户工程或测试输出。付费生成及推送更新须另行确认。
