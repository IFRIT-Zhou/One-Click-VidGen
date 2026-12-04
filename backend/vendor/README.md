# 离线兼容依赖

本目录仅用于已有便携版没有安装相应依赖时的回退加载，不改变运行环境。

`pypinyin/` 为 pypinyin 0.55.0 官方发布包的未修改纯 Python 源码和词典数据，遵循 MIT License。许可证保留在 `pypinyin-0.55.0.dist-info/licenses/LICENSE.txt`，上游元数据亦保留。

上游：https://github.com/mozillazg/python-pinyin

原始发行 wheel：`pypinyin-0.55.0-py2.py3-none-any.whl`

SHA-256：`d53b1e8ad2cdb815fb2cb604ed3123372f5a28c6f447571244aca36fc62a286f`

不分发安装器生成的本机入口脚本、安装路径记录或缓存。

`tomli/` 为 tomli 2.2.1 官方发布包的未修改纯 Python 源码，遵循 MIT License，许可证与元数据保留在 `tomli-2.2.1.dist-info/`。供 OCV MCP（plugins/codex_bridge/ocv_mcp/server.py）在 Python 3.10 且独立环境未安装 tomli 时读取 Codex 配置；Launcher 更新不会重装 runtime/ocv_mcp 的依赖，因此随源码提供。

上游：https://github.com/hukkin/tomli
