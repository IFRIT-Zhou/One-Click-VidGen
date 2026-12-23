# 智纽图片号池 · 接入与切换检查

第二条**手动**图片线路。默认仍为稳定版 `running` / `runninghub`。新渠道统一用 `method=apizn`、`provider=apizn`，不复用 `ican` 账号、素材或幂等请求，不在两条线路之间自动重发。ICAN 只供旧单查询、下载和原请求回放；项目换渠道需要用户明确选择。个人 API 不变。

## 上游合同与验证

- [智纽文档](https://ai.apizn.com/docs) 和 [公开模型/计价信息](https://ai.apizn.com/api/pricing)。当前固定 `gpt-image-2.5`、静态原生 1K、单请求一张，按画幅发送请求画布，**不保证结果精确像素**。检查时公示基础价 USD 0.01/张；实际分组倍率与账单需在开通前核对，不能直接当作 OCV 售价。
- 文生图：`POST /v1/images/generations`（JSON）；编辑：`POST /v1/images/edits`（multipart）。首选内联 base64。2026-12-23 本地用新适配器直连：1280×720 文生图 → 1672×941，使用该结果单参考图编辑 720×1280 → 941×1672。多参考图仅做模拟验证。尚无生产端到端验收。
- 额度合约：独立单图至多 4 张参考图，视频还受自身接口较低上限约束。单图预扣后按快照结算；父视频锁定分镜单价，子单不另扣。结果未知不换 Key 重发，未交付释放 OCV 预扣，不代表上游未计费。

## 生产配置（仅供维护窗口使用）

1. 以**在线最新源文件**为准，逐文件核验、备份，再合入实际差异。不要用仓库的旧 cloud-api 整目录覆盖现网的 R4、DeepSeek、动态项目或 Tela。复用现有 provider 字段，无新增表。发版前确认旧 ICAN 单图及父视频都无排队和在途，检查未结预扣；存在时先核实，禁止转派给智纽。
2. 服务端单独受限文件 `/etc/cloud-api-apizn.env`，由密钥管理渠道写入。设置 `APIZN_API_KEYS`（逗号分隔）和 `APIZN_IMAGE_PRICE_CNY=0.02`。默认 **0.02 积分/张**，50 张 1 积分，不另加托管费。环境变量优先于默认值，显式设为 0 或缺 Key 时不开放新单。已预扣的任务沿用原报价。并发 `APIZN_IMAGE_CONCURRENCY=1`，超时 `APIZN_IMAGE_TIMEOUT_SECONDS=300`。默认不允许下载外链；确有必要时仅在 `APIZN_IMAGE_DOWNLOAD_HOSTS` 添加经核实的精确 HTTPS 主机名。不得使用 ICAN 旧变量、旧域名、客户端配置或源码传递 Key。
3. 仅向服务端 API、处理图片的普通/动态视频 Worker 和[新图片 Worker](../systemd/cloud-api-apizn-image-worker.service)提供所需配置。预建独立目录 `/var/lib/cloud-api/apizn-images`，限服务用户读写；若自定义 `APIZN_IMAGE_STORAGE_DIR`，同步更改单元目录权限。保留历史 ICAN 文件目录与读取配置。退役旧 worker、移除旧密钥和旧监控环境引用；不要把智纽密钥交给原余额和消费探针。旧报表不覆盖智纽实际成本。
4. 先确保 Worker 已启动并能领取新渠道，再开放入口。用测试账号只读核验模型列表、`/image-pool/account-status?provider=apizn`、`/image-pool/quote`，核对 RH、历史单、账本；真实出图另确认。再发布桌面、OCV-T 与网页版。回退时先关闭新派发，排空已收任务，保留记录、素材、流水与历史读取路径；不重新启用 ICAN。

本地回归：在独立 Python 3.12 测试环境运行 `python -m pytest tests/test_apizn_pool.py tests/test_runninghub_fixed_price.py`，禁止使用生产数据库或真实上游配置。
