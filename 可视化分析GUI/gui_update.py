# -*- coding: utf-8 -*-
"""更新检查（v5.1.0）：问一次 GitHub，看有没有比当前更新的版本。

设计约束（都很具体，因为这是**启动路径上的网络请求**）
=====================================================
1. **绝不阻塞界面**：所有请求都在 QThread 里跑，主线程只接信号。
2. **绝不弹窗打扰**：「有新版」只在帮助菜单里把一项点亮，不弹对话框。
   用户主动点「检查更新」时才可能看到对话框。
3. **失败静默**：没网、超时、API 限流、公司代理拦掉——一律当"不知道"，
   记一行 debug 日志就结束，绝不让用户看到报错，也绝不影响程序启动。
4. **可关**：QSettings 里 ``update_check_enabled`` 关闭后一个包都不发。
5. **只发必要信息**：GET 一个公开仓库的 tags 列表，不带任何用户数据。
   不带本机路径、不带样品名、不带使用统计。

数据源选择
==========
用 GitHub 的 **tags** 接口而不是 releases：本仓库只打 tag、没建 release，
查 releases 会永远返回空列表，然后被误判成"已是最新"。

版本比较
========
复用 ``检查版本一致性.parse_version_tuple`` 的思路：三段逐段比，
不按字符串字典序（否则 "5.10.0" < "5.9.0"）。

用法
====
    checker = UpdateChecker(parent=self)      # 构造即静默开跑
    checker.finished.connect(self._on_update_result)
    checker.start()

    # 或者只做一次性同步查询（测试/命令行用）
    info = fetch_latest(timeout=5)
"""
import json
import logging
import ssl
import urllib.error
import urllib.request

from PyQt5.QtCore import QThread, pyqtSignal

# 更新源：GitHub 公开仓库。改这里等于换更新源。
GITHUB_OWNER = "ZhangRuijie66"
GITHUB_REPO = "SpectraLab"
TAGS_API = ("https://api.github.com/repos/{owner}/{repo}/tags"
            .format(owner=GITHUB_OWNER, repo=GITHUB_REPO))
RELEASES_PAGE = "https://github.com/{owner}/{repo}/releases".format(
    owner=GITHUB_OWNER, repo=GITHUB_REPO)

# 默认超时（秒）。启动路径上的检查用短的：慢网不该拖住任何东西。
DEFAULT_TIMEOUT = 5.0

# 设置键
SETTINGS_KEY = "update_check_enabled"
LAST_RESULT_KEY = "update_last_result"      # 缓存上次结果，避免每次启动都发请求


def parse_version(text):
    """'v5.1.0' / '5.1.0' / '5.1' -> 元组，便于逐段比较。

    非数字段一律当 0（tag 里偶尔会有 'v5.1.0-rc1' 这种，按 5.1.0 处理，
    不把预发布版判成"更新"——宁可漏报一个新版，也不要整天提示不需要的 rc）。
    """
    if not text:
        return ()
    s = str(text).strip().lstrip("vV")
    # 去掉 -rc1 / +build 之类的后缀
    for sep in ("-", "+", "_"):
        if sep in s:
            s = s.split(sep)[0]
    out = []
    for part in s.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if digits == "":
            break
        out.append(int(digits))
    return tuple(out)


def is_newer(latest, current):
    """latest 是否比 current 新（逐段比较，短的一方补 0）。"""
    a, b = parse_version(latest), parse_version(current)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def fetch_latest(timeout=DEFAULT_TIMEOUT, opener=None):
    """查最新 tag。

    :return: dict —— 成功时 {"ok": True, "latest": "v5.1.1", "url": ...}
             失败时 {"ok": False, "error": "人类可读原因"}（**不抛异常**）
    """
    req = urllib.request.Request(
        TAGS_API,
        headers={
            # GitHub API 要求带 UA，否则 403
            "User-Agent": "SpectraLab-UpdateCheck",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        ctx = ssl.create_default_context()
        op = opener or urllib.request.urlopen
        with op(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read(256 * 1024)          # 防御：别被超大响应拖住
        data = json.loads(raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": "HTTP %s" % e.code}
    except urllib.error.URLError as e:
        return {"ok": False, "error": "网络不可用：%s" % (e.reason,)}
    except (ssl.SSLError, OSError) as e:
        return {"ok": False, "error": "连接失败：%s" % (e,)}
    except Exception as e:                        # JSON 坏、结构不对……
        return {"ok": False, "error": "响应无法解析：%s" % (e,)}

    if not isinstance(data, list):
        return {"ok": False, "error": "响应不是 tag 列表"}
    if not data:
        return {"ok": False, "error": "仓库还没有任何 tag"}

    # 取版本号最大的那个（列表顺序按提交时间，不一定等于版本序）
    best = None
    for item in data:
        name = (item or {}).get("name") or ""
        if not parse_version(name):
            continue
        if best is None or parse_version(name) > parse_version(best):
            best = name
    if not best:
        return {"ok": False, "error": "tag 里没有可解析的版本号"}
    return {"ok": True, "latest": best, "url": RELEASES_PAGE}


class UpdateChecker(QThread):
    """后台查更新。构造后 ``start()``，完成时发 ``finished_check(dict)``。

    注意信号名不叫 ``finished``：QThread 自带同名信号，覆盖它会出问题。
    """

    finished_check = pyqtSignal(dict)

    def __init__(self, current_version, timeout=DEFAULT_TIMEOUT, parent=None):
        super().__init__(parent)
        self.current_version = str(current_version)
        self.timeout = timeout

    def run(self):
        try:
            info = fetch_latest(timeout=self.timeout)
        except Exception as e:                  # fetch_latest 自己已兜底，双保险
            info = {"ok": False, "error": str(e)}
        info["current"] = self.current_version
        info["has_update"] = bool(
            info.get("ok") and is_newer(info.get("latest"), self.current_version))
        try:
            self.finished_check.emit(info)
        except Exception:
            logging.debug("更新检查：发信号失败", exc_info=True)