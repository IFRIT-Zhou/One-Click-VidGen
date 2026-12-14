# OCV 可选组件

所有官方配套包均以 OCV 根目录为解压目标。解压后 `OCV_Launcher.exe` 应与 `runtime`、`tts`、`models` 同级；不要再额外套一层 OCV 文件夹。

```text
OCV/
  OCV_Launcher.exe
  plugins/                   OCV 插件，例如 Codex 制作桥
  runtime/tela/              可选 Tela 原生引擎（含 bin、assets）
  tts/
    IndexTTS25/              TTS 引擎、依赖和示例音色
    python/                  TTS 独立 Python
  models/
    tela/                    两档共用 H3 权重
    tts/indextts25/           TTS 主模型及辅助模型
```

基础便携版可不包含 Tela 和本地 TTS，继续使用视频 API、外部 ComfyUI 和线上配音。
需要本地功能时，下载相应引擎包与模型包，解压到同一个 OCV 根目录，再在软件中检查组件状态。
外部工作流节点请装在用户自己的 ComfyUI。旧的内置组件不会随更新删除，也不再作为视频生成入口。
通用包不包含本地视频引擎与权重。手动安装见 [本地模型安装](MODEL_INSTALL_GUIDE.md)。发布可选组件前须单独核对各自许可，并保留原许可和第三方声明。

## 整合包档位

以实际显存容量、内存、工作流、分辨率和时长标注测试条件，不以“3060 以上”“3080 以上”作为唯一门槛。
建议提供基础版、TTS 版、TTS + Tela 版，并分别列出已验证的配置。3080 的 10GB/12GB 与 3060 的 12GB 不能按型号直接排序。
H3 的部分工作流需要更大显存；本地 24GB 显卡测试通过不等于 10GB 显卡也能运行。发布包应使用已验证的工作流参数。

旧版迁移包和完整组件包解压后暂存在 `optional_packages/tela`，打开模型安装指引完成校验与安装。制包和分档见 [Tela 制包清单](TELA_PACKAGING.md)。
