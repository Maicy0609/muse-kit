# musekit

Muse（muse.ai）账号工作流助手：**注册 → 收码 → 登录 → 可用性复核**，并可选地给每个账号
一套独立浏览器指纹。

许可证：**CC BY-NC-SA 4.0**（署名 - 非商业性使用 - 相同方式共享，SPDX：`CC-BY-NC-SA-4.0`）。
见 [LICENSE](LICENSE)（CC 官方文本，未作改动）与 [NOTICE](NOTICE)（中文要点 + "衍生作品"的作者解读）。

| 条件 | 含义 |
|---|---|
| **BY** 名称标示 | 转载、修改、再分发须注明来源与作者，附协议或链接 |
| **NC** 非商业性 | 不得用于商业目的；商用请与作者单独协商授权 |
| **SA** 相同方式共享 | 修改后的作品须以同一协议 CC BY-NC-SA 4.0 发布 |

> 选型说明：
> 1. 官方标准许可中没有"强 copyleft + 禁止商用"这一组合：PolyForm 系列不含 Copyleft
>    变体，AGPL/GPL 又不允许附加"禁止商用"的限制。CC BY-NC-SA 4.0 是目前唯一被广泛
>    理解的 "SA + NC" 标准文本，其中 SA 即强 copyleft。
> 2. 代价：CC 官方不建议将 CC 协议用于软件；该许可没有专利授权条款，也不区分源码与
>    二进制。本项目体量小、无专利诉求，因此接受这一折中。
> 3. 许可含非商业条款，不属于 OSI 定义的开源许可；准确表述为"源码公开 / 非商业使用"。

可选依赖 tiny-py-fpbroser（Apache-2.0，通过 `.env` 的 `FPBROWSER_SRC` 指定路径）
> 仅以 import 方式使用，不随本仓库分发；如需一并分发，请保留其 Apache-2.0 声明。

---

## 它解决什么

| 环节 | 现实中的坑 | 这里的做法 |
|---|---|---|
| 验证码 | IMAP `SEARCH` 返回**序号**，`UID FETCH` 只认 **UID**；Gmail 旧会话看不到新邮件 | 全链路 UID 语义；轮询时 `NOOP` + 定期重选目录 |
| 收件人 | 转发邮件会被改写 `To` | 同时匹配 `To` / `Delivered-To` / `X-Original-To` 等 |
| 并发 | 会拿到上一个号的验证码 | 提交邮箱前记录 UID 水位，只认更新的邮件 |
| 可用性 | "注册成功"不等于能用，可能只是 Meta 账号或候补名单 | 一定要进到**有输入框的聊天界面**才算 usable |
| 风控 | 页面 `Something went wrong` 时继续硬刚会越跑越死 | 识别 risk 并熔断（默认连续 2 轮即停），`data/STOP` 急停 |
| 网络 | 香港出口反而打不开 App；本机 Clash/TUN 与调试端口冲突 | 默认直连（美国）；自动探测 7890；本地端口探测绕过环境代理 |
| 编码 | GBK 写的 `.bat` 被按 UTF-8 重存就会乱码 | `run.bat` 固定 GBK + CRLF；运行日志统一 UTF-8 |

---

## 安装

```bash
pip install playwright          # 使用系统已装的 Chrome，无需 playwright install
pip install -e .                # 安装 musekit（或直接用 PYTHONPATH=src）
```

配置：

```bash
copy .env.example .env
```

`.env` 里至少填三项：`GMAIL_USER`、`GMAIL_APP_PASSWORD`（16 位应用专用密码）、`MAIL_DOMAIN`。
可选：`LOCAL_HTTP_PROXY`（留空=自动探测：Windows 系统代理 → 环境变量 → 常见端口）、`FPBROWSER_SRC`（指纹模块源码目录）、`BROWSER_BACKEND=bitbrowser`（改用比特浏览器）。

---

## 使用

```bash
python -m musekit doctor                       # 先自检：代理、出口 IP、邮箱、指纹
python -m musekit mail --limit 10              # 看收件箱
python -m musekit register --rounds 1          # 注册 1 个号
python -m musekit register --login you@d.com   # 用已有邮箱 OTP 登录（不建号）
python -m musekit verify --email you@d.com     # 只复核某账号现在能不能用
python -m musekit forget --email you@d.com     # 删除记录 + 浏览器 profile
python -m musekit clean                        # 清理比特浏览器里不再需要的窗口
python -m musekit register --shifter us        # 经网页代理注册，出口走美国
python -m musekit open   --email you@d.com     # 开一个带登录态的窗口（不注册、不发码）
```

### 打开一个"已登录"的实例

```bash
# 1) 新工具自己注册的号：会话存在指纹 profile 里，直接开
python -m musekit open --email you@d.com

# 2) 复用一个已有的 Chrome 用户数据目录（例如旧版留下的 .pw-direct）
python -m musekit open --email you@d.com --data-dir .pw-direct

# 3) profile 里没有登录态时，顺手走一次 OTP 登录再打开
python -m musekit open --email you@d.com --login

# 4) 只开 300 秒就关（默认一直开着，关窗口或 Ctrl+C 结束）
python -m musekit open --email you@d.com --hold 300
```

`open` 会先判断三种状态再动作：**已登录**（有输入框）→ 直接可用；**候补名单** → 提示；
**未登录** → 提示补 `--login`。窗口内的操作由使用者自行完成，脚本不代为发送消息。

Windows 双击 `run.bat` 是同样的菜单（GBK 编码，中文不会乱码）。

另有一个交互式的账户管理器 `muse_manager.py`：列出本地账号，输入编号一键打开对应浏览器窗口
（`o2` = OTP 登录后启动，`d2` 看详情，`a` 添加账号，`q` 退出）；也可以直接 `python muse_manager.py 2` 启动第 2 个。

常用参数：`--keep` 保留浏览器、`--headless`、`--delay 30` 拉长间隔、
`--stop-after 1` 更保守的熔断、`--profile` 指定复用某个浏览器 profile、
`--browser bitbrowser` 用比特浏览器（本地 API 54345）。

`register` 过程里的两种情况：

* `Something went wrong` 不是失败，账号可能已在服务端建了一半：脚本会点网页代理顶栏的
  「后退」，再切到激活地区用同一邮箱重登（对应社区教程里的「后退重登」）；
* `Confirm you're human` / 自拍上传属于 Meta 的真人检查点（KYC），新号基本过不了，
  直接记为 `kyc` 并弃号；失败/风控的比特浏览器窗口会自动删除，不留占额度。

---

## 收信后端：IMAP 或自建 Vmail

```ini
MAIL_PROVIDER=imap                # 默认：Gmail IMAP + 域名转发
# 或
MAIL_PROVIDER=vmail
VMAIL_API_KEY=...
VMAIL_BASE=https://mail.rechicy.ccwu.cc
VMAIL_DOMAIN=rechicy.ccwu.cc
```

`vmail` 走后端接口：注册时按需新建邮箱（名字撞了自动换随机前缀重试），
轮询新邮件取验证码（实测 2–4 秒到手）。账号记录里会存 `mailbox_id`，
以后 `open --login` 可复用同一个邮箱。

> Cloudflare 会按 UA 拦截默认 `urllib` 请求（Error 1010），客户端已带浏览器 UA。

## 产出

```
data/accounts.json          可用账号（邮箱 / profile / 时间）
data/waitlist.json          进了候补名单的账号
data/verify.json            复核结果历史
data/failures.jsonl         失败与风控时间线（含截图名字）
logs/*.log                  每轮完整日志（UTF-8）
logs/shots/*.png            关键状态截图
profiles/                   普通模式下的 Chrome 配置目录
```

`accounts.json` 里的 `profile` 字段很重要：它指向浏览器会话所在，
`verify` / `--login` 时复用同一个 profile 就还是登录态，不用重新收码。

---

## 设计要点（为什么这样写）

- **只用 Playwright 持久化 context**：不依赖任何商业指纹浏览器的本地 API，也不开 CDP 端口
  （本机 9333 常被远程桌面软件占用，写死端口必炸）。
- **判定看控件、不看文案**：页面语言随地区变，`Continue` 可能变成 `继续`；因此按钮用
  `continue|继续|next` 这类正则，状态优先看"输入框在不在"。
- **输入逐字校验**：这些页面上的 React 输入框会吞字/乱序，一次性 `fill()` 经常失败，
  所以每个字符都回读比对，不对就整段重来。
- **失败要有痕迹**：每轮的截图、日志、失败原因都落盘，风控时才看得出规律。

---

## 质量门禁（必须全绿）

```bash
python -m mypy              # strict 模式，检查 src/ 与 tests/
python -m ruff check .      # 规则见 pyproject [tool.ruff.lint]
python -m ruff format --check .
python -m pytest tests -q   # 离线单测，不联网、不开浏览器
```

配置都在 `pyproject.toml`：`[tool.mypy] strict = true`（含 `warn_unreachable`）、
`[tool.ruff]` 选的是 E/W/F + I + N + UP + B + BLE + A + C4 + SIM + RET + PTH + RUF + PL，
外加上面这些命令的基线：**0 个 mypy 错误、0 个 ruff 告警、14 项断言全通过**。
唯一的放宽点是 `src/musekit/browser.py` 允许函数内导入——那是可选依赖
`tiny-py-fpbroser` 的扁平模块，必须等 `sys.path` 生效之后才 import。

## 已知限制

- 需要能收到 `*@MAIL_DOMAIN` 的转发邮件（通配转发）。
- Muse 的可用性随地区变化；默认走美国出口，如果换地区请自行验证 App 是否可用。
- 本工具只做流程自动化，不对账号用途、平台条款负责；请自行遵守目标服务的条款与当地法律。
