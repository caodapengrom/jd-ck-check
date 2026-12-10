# jd-ck-check

京东 Cookie（jdck）有效性检测 + 失效自动禁用 + 企业微信通知，专为**呆呆面板 / 青龙面板**设计。

纯 Python 标准库，无需 `pip install` 任何依赖。

## 功能

- 读取面板环境变量 `JD_COOKIE`（兼容青龙多账号 `&` 分隔格式）
- **已禁用的 `JD_COOKIE` 条目也会读取**：但不发送检测请求、不参与统计和禁用动作，只在报告的「已禁用账号（未检测，仅列出）」段落和企业微信通知中列出，方便随时掌握全部账号状态
- 逐账号双接口校验有效性：`me-api.jd.com/GetJDUserInfoUnion` 主接口 + `plogin.m.jd.com/islogin` 备用接口
- 失效判定（双保险，避免把有效 Cookie 误禁用）：
  - 双接口交叉验证：`me-api` + `islogin`，任一接口判有效即视为有效，仅两个接口都确认失效才判失效
    - 判定标准与 [faker2/jd_CheckCK.js](https://github.com/shufflewzc/faker2) 一致：`islogin == "1"` 有效、`"0"` 失效；`islogin` 用 jdapp UA（同 faker2），机房 IP 更稳
  - 连续失效确认：需连续 2 次判失效才真正禁用（首次只记录不禁用），抗机房 IP 临时风控误判
- 失效自动禁用（通过面板 API）：
  - 多账号条目部分失效 → 移除失效账号后写回，原值备份到本地 `jd_ck_disabled_backup.jsonl`
  - 整个条目全部失效 → 整条设为 `enabled=false`（值保留，可随时恢复）
- 企业微信通知：有效、无效、已禁用都推送（走面板已配置的推送渠道）
- 退出码：`0` 全有效 / `1` 有失效或异常 / `2` 未读到 Cookie

## 呆呆面板订阅配置（一键复制）

在面板「订阅管理」→「新建订阅」，把下面这一行**直接复制到「仓库地址」输入框**：

```
https://github.com/caodapengrom/jd-ck-check
```

对应的其他字段：

| 字段 | 填写内容 |
|---|---|
| 仓库地址（订阅链接） | `https://github.com/caodapengrom/jd-ck-check` |
| 白名单 | `jd_ck_check.py` |
| 同步频率（Cron） | `0 8 * * *`（可选，每天同步一次） |

> 仓库是公开的，**无需填 Token / SSH Key**，认证方式保持默认即可。

脚本头部已声明 `# cron: 0 8 * * *`（每天 08:00），拉取后会自动建成定时任务，默认执行「检测 + 禁用 + 通知」。

<details>
<summary>手动下载直链（不走订阅时用）</summary>

```
https://raw.githubusercontent.com/caodapengrom/jd-ck-check/main/jd_ck_check.py
```

</details>

## 手动运行

```bash
python3 jd_ck_check.py                 # 检测 + 禁用 + 通知
python3 jd_ck_check.py --dry-run       # 只预览，不改动、不通知（首次建议先跑这个）
python3 jd_ck_check.py --no-disable    # 只检测 + 通知，不改环境变量
python3 jd_ck_check.py --json          # JSON 输出
python3 jd_ck_check.py --debug         # 打印各接口原始返回，定位误判
```

## 可选环境变量

| 变量 | 说明 |
|---|---|
| `JD_COOKIE` | Cookie 内容（面板里配置即可，多账号用 `&` 分隔） |
| `JD_CK_CHECK_DELAY` | 账号间检测间隔秒数，默认 `0.3` |
| `JD_CK_CHECK_DISABLE=0` | 关闭自动禁用 |
| `JD_CK_CHECK_FAIL_THRESHOLD` | 连续失效几次才禁用，默认 `2`；设 `1` 则立即禁用 |
| `JD_CK_CHECK_NOTIFY=0` | 关闭通知 |
| `JD_CK_CHECK_NOTIFY_CHANNEL` | 指定通知渠道，如 `wecom_bot`；不设则广播到默认推送渠道 |
| `WECOM_WEBHOOK_URL` | 非面板环境下直发企业微信机器人 |

## 通知效果

- 有失效/异常：标题 `❌ 京东Cookie检测：N 失效 / M 异常（另 K 个已禁用未检测）`
- 全部有效：标题 `✅ 京东Cookie检测：N 个账号全部有效（另 K 个已禁用未检测）`

正文含逐账号明细（有效/失效/异常/已禁用四类）和禁用动作记录。已禁用账号只列出、不检测；重新在面板启用后会自动纳入下次检测。

## 安全

脚本内不含任何真实 Cookie 或凭据。它读取的是面板运行时注入的环境变量，不会把 Cookie 写回仓库或日志。
