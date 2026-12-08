# third_party：上游 SDK 的取用记录

这里不放文件，只放“我们用的是哪一版、从哪取得、sha256 多少”的凭据。
构建时 `packaging/build_debs.py` 按下面的 URL 下载对应 wheel，先校验 sha256，
再解包铺进连接器的 `/usr/lib/python3/dist-packages`；下载缓存就落在这个目录
（`*.whl` 已 gitignore，不会误入库）。

全程不调用 pip：只用 urllib 下载 + zipfile 解包 + dpkg-deb 打包。部署机上仍需
apt 装依赖，不需要 pip。

| 包 | 版本 | 装入 | 许可证 |
|---|---|---|---|
| `lark_oapi` | 1.7.1 | `connector-feishu` | MIT |
| `dingtalk_stream` | 0.24.3 | `connector-dingtalk` | MIT |
| `aibot`（分发名 `wecom-aibot-python-sdk`） | 1.0.2 | `connector-wecom` | MIT |

## 来源与校验

```
lark-oapi 1.7.1
  url    https://files.pythonhosted.org/packages/a5/32/3650ba9230ade1245fa8d6021c9fe8febd27c9b5fdec78ffa465dbbc962e/lark_oapi-1.7.1-py3-none-any.whl
  sha256 16945576a8c783a10e50911c00e421c1212fde3a76b2c2a6a4879b8606c1af8f
  上游   larksuite/oapi-sdk-python（飞书官方）

dingtalk-stream 0.24.3
  url    https://files.pythonhosted.org/packages/4c/44/102dede3f371277598df6aa9725b82e3add068c729333c7a5dbc12764579/dingtalk_stream-0.24.3-py3-none-any.whl
  sha256 2160403656985962878bf60cdf5adf41619f21067348e06f07a7c7eebf5943ad
  上游   open-dingtalk/dingtalk-stream-sdk-python（钉钉官方）

wecom-aibot-python-sdk 1.0.2
  url    https://files.pythonhosted.org/packages/ee/39/f2fab475f15d5bf596c4fa998ddd321b1400bcc6ae2e73d3e935db939379/wecom_aibot_python_sdk-1.0.2-py3-none-any.whl
  sha256 03df207c72021157506647cd9f4ee51b865a7f37d3b5df7f7af1b1c7e677db84
  上游   未找到官方仓库背书；企业微信公开的是 node 版 @wecom/aibot-node-sdk，
         这个 Python 包自称其移植，接口（WSClient / WSClientOptions / generate_req_id）
         与本项目代码一致
```

## 升级步骤

1. 取新版本 wheel 的 sha256（`sha256sum xxx.whl`）
2. 改 `packaging/build_debs.py` 里的 `THIRD_PARTY` 表（wheel 名 / sha256 / url / upstream）
3. 同步改本文件的表格与凭据
4. 删掉本地缓存的旧 `*.whl`，重跑打包，确认 Depends 无需变动
