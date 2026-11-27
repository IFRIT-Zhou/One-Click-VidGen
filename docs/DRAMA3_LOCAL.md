# Drama 3 可选本地配音（试验）

Built with Fish Audio.

本次 OCV 更新仅包含接入代码和界面，不包含第三方引擎、依赖、模型权重、参考音频或用户文字稿，也不会自动下载或替换现有 IndexTTS。尚未安装时请继续使用原来的配音引擎。

## 当前适配规格

- Windows CUDA 版 audio.cpp v0.9.6，需支持 `--family fish_drama3`。下载后保留发行包的完整配套文件，不要只复制 exe。
- 社区量化模型仓库：<https://huggingface.co/Jmica/Drama-3-GGUF>。
- 文件：`drama-3-backbone-8bit-experts-Q3_K_S.gguf`，20,325,204,480 字节。
- SHA256：`c3f86b7e831e05769f21561950d6604d48edda684aa123b7ca763314fc5a6223`。
- 模型原作者与许可入口：<https://huggingface.co/fishaudio/drama-3>。第三方组件与权重不因 OCV 的许可自动获得再分发或托管授权。

## 手动放置

默认相对于 OCV 根目录：

```text
runtime/drama3-eval/
  engine/audiocpp_cli.exe
  engine/（引擎发行包的配套文件）
  models/drama-3-backbone-8bit-experts-Q3_K_S.gguf
```

可以用进程环境变量 `OCV_DRAMA3_HOME` 指向包含 engine 与 models 的目录。当前适配器只识别上述量化文件，不是任意 GGUF 通用加载器。OCV 的安装状态检查是文件存在与大小检查，不替代下载后的 SHA256 校验。

## 使用与边界

重启 OCV 后选择 Drama 3（试验），上传并选中 3–30 秒参考音频，同时填写与音频一致的文字稿。检查参数回顾中的文字稿。确保有声音使用授权。

长文采用智能分段，每次最多 300 UTF-8 字节，顺序合成；当前参数为 context_length=2048、max_tokens=800、12 层专家卸载到 CPU。此策略降低单次负载，但不保证所有显卡都不会显存不足。不要同时运行其他大型 GPU 生成任务；未对所有硬件进行兼容性认证。

缺少组件、音频时长不合格、输出达到长度上限均会明确报错，不会自动改用收费云端引擎。安装引导和一键下载尚未提供；后续下载教程以这份适配规格为准。
