# Drama 3 可选本地配音（试验）

Built with Fish Audio.

本功能为可选项。OCV 不会在启动、打开配音页或选择 Drama 3 时自动下载，不替换 IndexTTS，也不经由 OCV 集群代跑。

## Windows 本地按需安装

1. 在本地免登录工作台的声音设置选择「本地 GPU · Drama 3（试验）」。只使用 IndexTTS-2.5 时可直接跳过。
2. 阅读 Fish Audio 社区许可，确认有权使用后勾选同意，点击「下载并安装 Drama 3」。从 [audio.cpp 发行页](https://github.com/0xShug0/audio.cpp/releases/tag/v0.9.6) 和下列量化模型仓库下载，共约 19.4 GiB。建议预留 24 GiB；只使用有授权的参考音。
3. 保持 OCV 运行，下载后自动校验 SHA-256。中断后从同一入口继续。显示「组件就绪」后再填写参考音文字稿。
4. 无法访问上游时，可在可联网的设备下载下列两个文件，校验后按下方结构放置，再回到原页面重新检查。若已有不完整的 engine 目录或同名损坏模型，请先手工备份后再处理；安装器不会覆盖。

## 当前适配规格

- Windows CUDA 版 audio.cpp v0.9.6，需支持 `--family fish_drama3`。下载后保留发行包的完整配套文件，不要只复制 exe。
- 引擎文件：`audio-v0.9.6-bin-windows-x64-cuda12.4.zip`，SHA256：`ff7783e29b02e9006fa4304b9cdeffa030cd5a184998090f769f0a1d221b2698`。便携包默认安装目录会为配音子进程提供随包 PyTorch 的 CUDA 12 库，不修改系统环境变量。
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

缺少组件、音频时长不合格、输出达到长度上限均会明确报错，不会自动改用收费云端引擎。设置了自定义 OCV_DRAMA3_HOME 时仅支持手动部署。
