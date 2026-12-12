"""musekit — Muse 账号工作流助手（注册 / 登录 / 可用性复核）。

License: CC BY-NC-SA 4.0 (non-commercial, share-alike); see LICENSE.

模块划分：
    config    路径、.env、Settings
    netip     代理探测、出口 IP、空闲端口
    mailer    IMAP 收码（UID 语义、会话刷新、水位过滤）
    browser   指纹 profile（可选 tiny-py-fpbroser）或普通 Chrome 配置目录
    pageops   页面原子操作与状态判定（语言无关）
    flow      主流程与"真可用性"判定
    store     accounts / waitlist / failures 落盘（加锁 + 去重）
    cli       子命令入口
"""

__version__ = "2.0.0"
