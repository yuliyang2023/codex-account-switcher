#!/usr/bin/env python3
"""多 Codex 账号切换工具。

登录凭据分别保存；运行时共用会话目录，切换后可恢复原会话。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import datetime as datetime_module
import fcntl
import getpass
import http.client
import json
import os
import re
import shlex
import shutil
import selectors
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit


DEFAULT_SLOTS = ("1", "2")
AUTH_FILE = "auth.json"
PROXY_URL_FIELD = "cxs_proxy_base_url"
PROXY_CATALOG_FILE = "proxy-models.json"
CODEX_MODEL_IDENTITY = re.compile(r"(?m)^(You are Codex), an agent based on GPT-[\w]+(?:[.-][\w]+)*(?=\.)")
CONFIG_FILE = "config.toml"
STATE_FILE = "state.json"
STORE_LINE = 'cli_auth_credentials_store = "file"'
STORE_RE = re.compile(r"(?m)^\s*cli_auth_credentials_store\s*=.*(?:\n|$)")


class SwitcherError(RuntimeError):
    pass


def root_path() -> Path:
    value = os.environ.get("CODEX_SWITCHER_HOME")
    return Path(value).expanduser() if value else Path.home() / ".codex-switcher"


def slot(value: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise SwitcherError("账号槽位必须是正整数，例如 1、2、3。")
    return str(value)


def account_slots(root: Path) -> List[str]:
    """兼容原有槽位，并发现按需创建的账号目录。"""
    slots = set(DEFAULT_SLOTS)
    slots.add(slot(load_state(root)["active"]))
    accounts = root / "accounts"
    if accounts.is_dir():
        slots.update(path.name for path in accounts.iterdir()
                     if path.is_dir() and re.fullmatch(r"[1-9][0-9]*", path.name))
    return sorted(slots, key=lambda value: (len(value), value))


def slot_argument(value: str) -> str:
    try:
        return slot(value)
    except SwitcherError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass


def private_file(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        pass


def write_atomic(path: Path, text: str) -> None:
    private_dir(path.parent)
    fd, temporary = tempfile.mkstemp(prefix=".cxs-", dir=str(path.parent))
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        private_file(temp_path)
        os.replace(str(temp_path), str(path))
    finally:
        if temp_path.exists():
            temp_path.unlink()


def default_state() -> Dict[str, Any]:
    return {"active": "1", "labels": {"1": "账号 1", "2": "账号 2"}}


def load_state(root: Path) -> Dict[str, Any]:
    path = root / STATE_FILE
    if not path.exists():
        return default_state()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SwitcherError("state.json 损坏，请检查该文件。") from exc
    if not isinstance(state, dict):
        raise SwitcherError("state.json 格式不正确。")
    state.setdefault("active", "1")
    state.setdefault("labels", {"1": "账号 1", "2": "账号 2"})
    slot(str(state["active"]))
    return state


def save_state(root: Path, state: Dict[str, Any]) -> None:
    write_atomic(root / STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def account_home(root: Path, account_slot: str) -> Path:
    return root / "accounts" / slot(account_slot)


def ensure_config(home: Path, source: Optional[Path] = None) -> None:
    private_dir(home)
    target = home / CONFIG_FILE
    if source is not None and source.exists():
        content = source.read_text(encoding="utf-8")
    elif target.exists():
        content = target.read_text(encoding="utf-8")
    else:
        content = ""
    content = STORE_RE.sub("", content)
    if content and not content.endswith("\n"):
        content += "\n"
    write_atomic(target, STORE_LINE + "\n" + content)


def init_layout(root: Path) -> None:
    private_dir(root)
    private_dir(root / "accounts")
    for account_slot in account_slots(root):
        home = account_home(root, account_slot)
        private_dir(home)
        ensure_config(home)
    if not (root / STATE_FILE).exists():
        save_state(root, default_state())


def codex_binary() -> str:
    configured = os.environ.get("CODEX_BIN")
    if configured:
        return configured
    executable = shutil.which("codex")
    if not executable:
        raise SwitcherError("找不到 codex 命令，请先安装 Codex CLI，或设置 CODEX_BIN。")
    return executable


def codex_env(home: Path) -> Dict[str, str]:
    environment = os.environ.copy()
    environment["CODEX_HOME"] = str(home)
    return environment


def current_slot(root: Path) -> str:
    return slot(load_state(root)["active"])


def token_claims(token: Any) -> Dict[str, Any]:
    if not isinstance(token, str):
        return {}
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error):
        return {}
    return claims if isinstance(claims, dict) else {}


def email_from_mapping(value: Any) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    candidates = [value.get("email")]
    profile = value.get("https://api.openai.com/profile")
    if isinstance(profile, dict):
        candidates.append(profile.get("email"))
    for candidate in candidates:
        if isinstance(candidate, str) and "@" in candidate:
            return candidate
    return None


def account_email(home: Path) -> Optional[str]:
    """读取本地登录凭据中的邮箱，不返回或记录 token 内容。"""
    auth_path = home / AUTH_FILE
    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(auth, dict):
        return None

    candidates: List[Any] = [auth]
    tokens = auth.get("tokens")
    if isinstance(tokens, dict):
        candidates.extend([tokens, token_claims(tokens.get("id_token"))])

    for candidate in candidates:
        email = email_from_mapping(candidate)
        if email:
            return email
    return None


def account_title(item: Dict[str, Any]) -> str:
    email = item.get("email")
    return "账号 %s（%s）" % (item["slot"], email) if email else "账号 %s" % item["slot"]


def login_status(root: Path, account_slot: str) -> Dict[str, Any]:
    home = account_home(root, account_slot)
    email = account_email(home)
    try:
        result = subprocess.run(
            [codex_binary(), "login", "status"],
            env=codex_env(home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        return {"slot": account_slot, "email": email, "logged_in": False, "error": str(exc)}
    output = ((result.stdout or "") + " " + (result.stderr or "")).lower()
    mode = "chatgpt" if "chatgpt" in output else "api" if "api key" in output else None
    return {
        "slot": account_slot,
        "email": email,
        "logged_in": result.returncode == 0,
        "mode": mode,
        "error": None if result.returncode == 0 else "未登录",
    }


def login(root: Path, account_slot: str, device_auth: bool) -> int:
    home = account_home(root, account_slot)
    private_dir(home)
    ensure_config(home)
    command = [codex_binary(), "login"]
    if device_auth:
        command.append("--device-auth")
    try:
        return subprocess.run(command, env=codex_env(home), check=False).returncode
    except OSError as exc:
        raise SwitcherError("启动 codex login 失败：%s" % exc) from exc


def proxy_base_url(value: str) -> str:
    try:
        if any(character.isspace() or ord(character) < 32 for character in value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.query or url.fragment):
            raise ValueError
        _ = url.port
    except ValueError as exc:
        raise SwitcherError("请输入有效的 HTTP 或 HTTPS API 地址，且地址中不要包含凭据、查询参数或片段。") from exc
    return urlunsplit((url.scheme, url.netloc, url.path.rstrip("/") or "/v1", "", ""))


def login_proxy(root: Path, account_slot: str, base_url: str) -> int:
    address = proxy_base_url(base_url)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = (getpass.getpass("API Key: ") if sys.stdin.isatty() else sys.stdin.read()).strip()
    except (EOFError, getpass.GetPassWarning) as exc:
        raise SwitcherError("请通过可隐藏输入的终端或标准输入提供 API Key。") from exc
    if not key or any(character.isspace() or ord(character) < 33 or ord(character) > 126
                      for character in key):
        raise SwitcherError("请输入有效的 API Key。")
    credential = {"OPENAI_API_KEY": key, PROXY_URL_FIELD: address}
    home = account_home(root, account_slot)
    ensure_config(home)
    write_atomic(home / AUTH_FILE, json.dumps(credential) + "\n")
    print("已保存账号 %s 的 API 配置。" % account_slot)
    return 0


def bundled_model_instructions() -> str:
    with tempfile.TemporaryDirectory(prefix="cxs-catalog-") as directory:
        env = codex_env(Path(directory))
        for name in ("CODEX_API_KEY", "OPENAI_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
            env.pop(name, None)
        try:
            result = subprocess.run([codex_binary(), "debug", "models"], cwd=directory, env=env,
                                    capture_output=True, text=True, check=True, timeout=15)
            return json.loads(result.stdout)["models"][0]["base_instructions"]
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            raise SwitcherError("无法从本机 Codex 读取模型指令模板。") from exc


def refresh_proxy_catalog(root: Path, account_slot: str) -> int:
    home = account_home(root, account_slot)
    credential = home / AUTH_FILE
    original_auth = auth_text(credential)
    auth = json.loads(original_auth)
    address = auth.get(PROXY_URL_FIELD)
    key = auth.get("OPENAI_API_KEY")
    if not isinstance(address, str) or not isinstance(key, str) or not key:
        raise SwitcherError("只有配置了代理地址和 API Key 的槽位可以刷新模型。")

    url = urlsplit(proxy_base_url(address))
    connection_type = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(url.hostname, url.port, timeout=10)
    try:
        connection.request("GET", url.path + "/models", headers={"Authorization": "Bearer " + key})
        response = connection.getresponse()
        if response.status != 200:
            raise SwitcherError("读取代理模型失败（HTTP %d）。" % response.status)
        payload = json.loads(response.read(2 * 1024 * 1024))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SwitcherError("无法读取代理的 /models 响应。") from exc
    finally:
        connection.close()

    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise SwitcherError("代理的 /models 没有返回 OpenAI 兼容的模型列表。")
    model_ids = list(dict.fromkeys(entry["id"] for entry in entries
                                   if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                                   and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", entry["id"])))
    if not model_ids:
        raise SwitcherError("代理没有返回可用的模型 ID。")

    # A standard /models response advertises IDs without Codex capability metadata.
    instructions = CODEX_MODEL_IDENTITY.sub(r"\1, a coding agent", bundled_model_instructions(), count=1)
    models = [{
        "slug": model_id,
        "display_name": model_id,
        "visibility": "list",
        "supported_in_api": True,
        "priority": index,
        "supported_reasoning_levels": [],
        "shell_type": "unified_exec",
        "support_verbosity": False,
        "supports_reasoning_summary_parameter": False,
        "include_apps_usage_instructions": False,
        "base_instructions": instructions,
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "experimental_supported_tools": [],
        "input_modalities": ["text"],
    } for index, model_id in enumerate(model_ids)]
    if auth_text(credential) != original_auth:
        raise SwitcherError("刷新期间槽位凭据已更改，请重新读取模型。")
    write_atomic(home / PROXY_CATALOG_FILE, json.dumps({"models": models}, indent=2) + "\n")
    print("已刷新账号 %s 的代理模型目录（%d 个）。" % (account_slot, len(models)))
    return 0


def import_account(root: Path, account_slot: str, source: Path, confirmed: bool) -> None:
    if not confirmed:
        raise SwitcherError("导入会复制本地登录凭据，请加 --yes 确认。")
    source = source.expanduser().resolve()
    source_auth = source / AUTH_FILE
    target = account_home(root, account_slot)
    target_auth = target / AUTH_FILE
    if not source_auth.exists():
        raise SwitcherError("源目录没有 auth.json，请直接运行 login %s。" % account_slot)
    if source_auth.resolve() == target_auth.resolve():
        return
    private_dir(target)
    shutil.copyfile(str(source_auth), str(target_auth))
    private_file(target_auth)
    source_config = source / CONFIG_FILE
    ensure_config(target, source_config if source_config.exists() else None)


def json_lines(text: str) -> Iterable[Dict[str, Any]]:
    for line in text.splitlines():
        try:
            value = json.loads(line.strip())
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value


def send_json(process: subprocess.Popen, message: Dict[str, Any]) -> None:
    if process.stdin is None:
        raise OSError("app-server stdin 不可用")
    process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
    process.stdin.flush()


def read_app_server(
    process: subprocess.Popen,
    response_id: int,
    timeout: float,
    accept_rate_update: bool = False,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """读取 app-server 消息，直到目标响应或超时，不等待长驻进程退出。"""
    if process.stdout is None or process.stderr is None:
        return None, []
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
    selector.register(process.stderr, selectors.EVENT_READ, "stderr")
    stderr_lines: List[str] = []
    deadline = time.monotonic() + timeout
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            events = selector.select(remaining)
            if not events:
                break
            for key, _ in events:
                line = key.fileobj.readline()
                if not line:
                    selector.unregister(key.fileobj)
                    continue
                if key.data == "stderr":
                    stderr_lines.append(line.strip())
                    continue
                try:
                    message = next(json_lines(line))
                except StopIteration:
                    continue
                if message.get("id") == response_id:
                    return message, stderr_lines
                if accept_rate_update and message.get("method") == "account/rateLimits/updated":
                    params = message.get("params")
                    if isinstance(params, dict):
                        return {"id": response_id, "result": params}, stderr_lines
    finally:
        selector.close()
    return None, stderr_lines


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def query_quota(root: Path, account_slot: str) -> Dict[str, Any]:
    """读取当前 Codex CLI app-server 的 rate-limit snapshot。"""
    home = account_home(root, account_slot)
    identity = {"slot": account_slot, "email": account_email(home)}
    credential = home / AUTH_FILE
    if credential.exists():
        try:
            if json.loads(auth_text(credential)).get(PROXY_URL_FIELD):
                return {**identity, "error": "CLIProxyAPI 槽位不提供 ChatGPT 订阅额度。"}
        except SwitcherError as exc:
            return {**identity, "error": str(exc)}
    process = None
    try:
        process = subprocess.Popen(
            [codex_binary(), "app-server", "--stdio"],
            env=codex_env(home),
            cwd=str(home),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        send_json(process, {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "codex-account-switcher", "version": "1.0.0"},
                "capabilities": {"experimentalApi": True},
            },
        })
        initialize_response, stderr_lines = read_app_server(process, 1, 10)
        if initialize_response is None:
            detail = stderr_lines[-1] if stderr_lines else "初始化超时（10 秒）"
            return {**identity, "error": detail[:240]}
        if initialize_response.get("error"):
            error = initialize_response["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            return {**identity, "error": str(message)[:240]}
        send_json(process, {"method": "initialized"})
        send_json(process, {"id": 2, "method": "account/rateLimits/read", "params": None})
        response, stderr_lines = read_app_server(process, 2, 20, accept_rate_update=True)
        if response is None:
            detail = stderr_lines[-1] if stderr_lines else "读取额度超时（20 秒）"
            return {**identity, "error": detail[:240]}
    except (OSError, ValueError) as exc:
        return {**identity, "error": "app-server 通信失败：%s" % exc}
    finally:
        if process is not None:
            stop_process(process)
    if response.get("error"):
        error = response["error"]
        message = error.get("message") if isinstance(error, dict) else str(error)
        return {**identity, "error": str(message)[:240]}
    result = response.get("result")
    return {**identity, "result": result} if isinstance(result, dict) else {**identity, "error": "额度响应格式不受支持。"}


def buckets(result: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    grouped = result.get("rateLimitsByLimitId")
    if isinstance(grouped, dict):
        values = [(str(name), value) for name, value in grouped.items() if isinstance(value, dict)]
        if values:
            return values
    single = result.get("rateLimits")
    return [("codex", single)] if isinstance(single, dict) else []


def reset_at(value: Any, date_format: str = "%m-%d %H:%M") -> str:
    try:
        timestamp = int(value)
        return datetime_module.datetime.fromtimestamp(timestamp).strftime(date_format) if timestamp > 0 else "未知"
    except (TypeError, ValueError, OverflowError, OSError):
        return "未知"


def window_line(name: str, window: Dict[str, Any]) -> str:
    duration = window.get("windowDurationMins")
    label = "5 小时" if duration == 300 else "每周" if duration == 10080 else "%s 分钟" % duration if duration else name
    try:
        used = max(0, min(100, int(window.get("usedPercent"))))
        remaining = 100 - used
        usage = "已用 %d%%，剩余 %d%%" % (used, remaining)
    except (TypeError, ValueError):
        usage = "已用未知，剩余未知"
    return "%s：%s，重置 %s" % (label, usage, reset_at(window.get("resetsAt")))


def quota_text(snapshot: Dict[str, Any], active: bool) -> List[str]:
    title = "%s%s" % (account_title(snapshot), " [当前]" if active else "")
    lines = [title]
    if snapshot.get("error"):
        lines.append("  状态：%s" % snapshot["error"])
        return lines
    result = snapshot["result"]
    all_buckets = buckets(result)
    for name, item in all_buckets:
        if item.get("planType"):
            lines.append("  套餐：%s" % item["planType"])
        if isinstance(item.get("primary"), dict):
            lines.append("  " + window_line("主要窗口", item["primary"]))
        if isinstance(item.get("secondary"), dict):
            lines.append("  " + window_line("次要窗口", item["secondary"]))
        credits = item.get("credits")
        if isinstance(credits, dict):
            if credits.get("unlimited"):
                lines.append("  credits：不限")
            elif credits.get("balance") is not None:
                lines.append("  credits：%s" % credits["balance"])
    reset_credits = result.get("rateLimitResetCredits")
    if isinstance(reset_credits, dict):
        count = reset_credits.get("availableCount", 0)
        lines.append("  可用重置次数：%s" % count)
        details = reset_credits.get("credits")
        credits = [item for item in details if isinstance(item, dict)] if isinstance(details, list) else []
        for index, credit in enumerate(credits, 1):
            expiry = "永不过期" if "expiresAt" in credit and credit["expiresAt"] is None else reset_at(credit.get("expiresAt"), "%Y-%m-%d %H:%M")
            lines.append("    重置 %s 到期：%s" % (index, expiry))
        if isinstance(count, int) and count > len(credits):
            lines.append("    %s重置到期时间：接口未返回" % ("其余" if credits else ""))
    if not all_buckets:
        lines.append("  状态：没有可用额度窗口")
    return lines


def show_status(root: Path, as_json: bool) -> int:
    state = load_state(root)
    result = [login_status(root, account_slot) for account_slot in account_slots(root)]
    for item in result:
        item["active"] = item["slot"] == state["active"]
    if as_json:
        print(json.dumps({"active": state["active"], "accounts": result}, ensure_ascii=False, indent=2))
    else:
        active_item = next(item for item in result if item["active"])
        print("当前账号：%s" % account_title(active_item))
        for item in result:
            marker = "*" if item["active"] else " "
            mode = "（%s）" % item["mode"] if item.get("mode") else ""
            print("%s %s：%s%s" % (marker, account_title(item), "已登录" if item["logged_in"] else "未登录", mode))
    return 0


def show_quota(root: Path, account_slot: Optional[str], as_json: bool) -> int:
    state = load_state(root)
    selected = [slot(account_slot)] if account_slot else account_slots(root)
    result = [query_quota(root, item) for item in selected]
    if as_json:
        print(json.dumps({"active": state["active"], "accounts": result}, ensure_ascii=False, indent=2))
    else:
        print("\n\n".join("\n".join(quota_text(item, item["slot"] == state["active"])) for item in result))
    return 0 if all("error" not in item for item in result) else 1


def session_home(root: Path) -> Path:
    state = load_state(root)
    return Path(state.get("session_home") or os.environ.get("CODEX_SESSION_HOME")
                or str(Path.home() / ".codex")).expanduser().resolve()


def auth_text(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
        value = json.loads(text)
    except (OSError, ValueError) as exc:
        raise SwitcherError("无法读取有效登录凭据：%s；请先 login 或 import。" % path) from exc
    if not isinstance(value, dict) or not (value.get("tokens") or value.get("OPENAI_API_KEY")
                                         or value.get("agent_identity")
                                         or value.get("personal_access_token")):
        raise SwitcherError("登录凭据为空：%s" % path)
    return text


def run_codex(root: Path, arguments: List[str]) -> int:
    selected = current_slot(root)
    credential = account_home(root, selected) / AUTH_FILE
    # Validate everything before replacing the shared runtime credentials.
    text = auth_text(credential)
    account_auth = json.loads(text)
    address = None
    if PROXY_URL_FIELD in account_auth:
        value = account_auth[PROXY_URL_FIELD]
        key = account_auth.get("OPENAI_API_KEY")
        if not isinstance(value, str) or not isinstance(key, str) or not key:
            raise SwitcherError("API 槽位的凭据不完整，请重新登录。")
        address = proxy_base_url(value)
        text = json.dumps({"OPENAI_API_KEY": key}) + "\n"
    executable = codex_binary()
    shared = session_home(root)
    private_dir(shared)
    if shared in [account_home(root, item).resolve() for item in account_slots(root)]:
        raise SwitcherError("会话目录必须与账号凭据目录分开。")
    with (shared / ".switcher.lock").open("a") as lock:
        private_file(shared / ".switcher.lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SwitcherError("已有切换工具启动的 Codex 正在运行；请先退出该进程。") from exc
        runtime_auth = shared / AUTH_FILE
        backup = shared / "auth.before-switcher.json"
        previous_auth = runtime_auth.read_text(encoding="utf-8") if runtime_auth.exists() else None
        if previous_auth is not None and not backup.exists():
            write_atomic(backup, previous_auth)
        command = [executable, "-c", 'cli_auth_credentials_store="file"']
        if address is not None:
            # Keep the built-in provider ID so accounts can resume the same threads.
            command.extend(["-c", 'model_provider="openai"', "-c",
                            "openai_base_url=" + json.dumps(address, ensure_ascii=False)])
            catalog = credential.with_name(PROXY_CATALOG_FILE)
            if catalog.is_file() and catalog.stat().st_mtime_ns >= credential.stat().st_mtime_ns:
                default_model = json.loads(catalog.read_text(encoding="utf-8"))["models"][0]["slug"]
                command.extend(["-c", "model_catalog_json=" + json.dumps(str(catalog), ensure_ascii=False),
                                "-c", "model=" + json.dumps(default_model),
                                "-c", 'model_reasoning_effort="none"'])
        # New releases can reuse a daemon that still holds another account's auth.
        help_result = subprocess.run([executable, "--help"], stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, check=False)
        interactive = not arguments or arguments[0].startswith("-") or arguments[0] in ("resume", "fork")
        if interactive and "--no-daemon" in help_result.stdout and "--no-daemon" not in arguments:
            command.append("--no-daemon")
        command.extend(arguments)
        environment = codex_env(shared)
        environment["CODEX_ACCOUNT_SLOT"] = selected
        if address is not None:
            environment.pop("CODEX_API_KEY", None)
            environment.pop("OPENAI_API_KEY", None)
        state = load_state(root)
        state["active"] = selected
        save_state(root, state)
        write_atomic(runtime_auth, text)
        try:
            return subprocess.run(command, env=environment, check=False).returncode
        finally:
            if address is not None:
                # Avoid leaving the proxy key as the default credential for plain codex.
                if previous_auth is None:
                    runtime_auth.unlink(missing_ok=True)
                else:
                    write_atomic(runtime_auth, previous_auth)
            elif runtime_auth.exists():
                write_atomic(credential, auth_text(runtime_auth))


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="codex-switcher", description="多 Codex 账号切换、状态和额度工具")
    result.add_argument("--root", type=Path, help="账号目录，默认 ~/.codex-switcher")
    commands = result.add_subparsers(dest="command")
    commands.add_parser("init", help="初始化账号目录；更多账号通过 login 或 import 添加")
    import_command = commands.add_parser("import", help="导入现有 CODEX_HOME 的文件凭据")
    import_command.add_argument("slot", type=slot_argument, metavar="账号编号")
    import_command.add_argument("--source", type=Path, help="源 CODEX_HOME，默认当前 CODEX_HOME 或 ~/.codex")
    import_command.add_argument("--yes", action="store_true")
    login_command = commands.add_parser("login", help="登录指定账号；默认使用 device-auth")
    login_command.add_argument("slot", type=slot_argument, metavar="账号编号")
    login_mode = login_command.add_mutually_exclusive_group()
    login_mode.add_argument("--device-auth", action="store_true", help="显式选择设备码登录（默认）")
    login_mode.add_argument("--browser-auth", action="store_true", help="改用浏览器 OAuth 登录")
    login_mode.add_argument("--base-url", metavar="URL", help="使用 API Key 登录 CLIProxyAPI；从终端或标准输入读取 Key")
    models_command = commands.add_parser("models", help="刷新代理账号的 Codex 模型目录")
    models_command.add_argument("slot", nargs="?", type=slot_argument)
    logout_command = commands.add_parser("logout", help="退出指定账号")
    logout_command.add_argument("slot", type=slot_argument, metavar="账号编号")
    status_command = commands.add_parser("status", help="显示登录状态")
    status_command.add_argument("--json", action="store_true")
    quota_command = commands.add_parser("quota", help="显示额度")
    quota_command.add_argument("slot", nargs="?", type=slot_argument, metavar="账号编号")
    quota_command.add_argument("--json", action="store_true")
    use_command = commands.add_parser("use", aliases=["switch"], help="切换默认账号")
    use_command.add_argument("slot", type=slot_argument, metavar="账号编号")
    path_command = commands.add_parser("path", help="打印账号 CODEX_HOME")
    path_command.add_argument("slot", type=slot_argument, metavar="账号编号")
    env_command = commands.add_parser("env", help="打印账号环境变量")
    env_command.add_argument("slot", type=slot_argument, metavar="账号编号")
    run_command = commands.add_parser("run", aliases=["exec"], help="用当前账号启动 codex")
    run_command.add_argument("arguments", nargs=argparse.REMAINDER)
    resume_command = commands.add_parser("resume", help="使用指定账号恢复共用目录中的会话")
    resume_command.add_argument("slot", nargs="?", type=slot_argument, metavar="账号编号")
    resume_command.add_argument("--session", help="指定会话 ID；默认恢复当前项目最近会话")
    commands.add_parser("current", help="显示默认账号")
    return result


def main(arguments: Optional[List[str]] = None) -> int:
    command_parser = parser()
    args = command_parser.parse_args(arguments)
    root = (args.root if args.root else root_path()).expanduser().resolve()
    try:
        if args.command == "init":
            init_layout(root)
            print("已初始化账号目录：%s；可通过 login <编号> 或 import <编号> 添加更多账号。" % (root / "accounts"))
            return 0
        init_layout(root)
        if args.command == "import":
            source = args.source or Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
            import_account(root, args.slot, source, args.yes)
            state = load_state(root)
            state["session_home"] = str(source.expanduser().resolve())
            save_state(root, state)
            print("已将凭据导入账号 %s；共用会话目录：%s。" % (args.slot, session_home(root)))
            return 0
        if args.command == "login":
            if args.base_url is not None:
                return login_proxy(root, args.slot, args.base_url)
            return login(root, args.slot, not args.browser_auth)
        if args.command == "models":
            return refresh_proxy_catalog(root, args.slot or current_slot(root))
        if args.command == "logout":
            return subprocess.run([codex_binary(), "logout"], env=codex_env(account_home(root, args.slot)), check=False).returncode
        if args.command == "status":
            return show_status(root, args.json)
        if args.command == "quota":
            return show_quota(root, args.slot, args.json)
        if args.command in ("use", "switch"):
            state = load_state(root)
            state["active"] = slot(args.slot)
            save_state(root, state)
            print("已切换到账号 %s；新的 codex 进程将使用该账号。" % args.slot)
            return 0
        if args.command == "path":
            print(account_home(root, args.slot))
            return 0
        if args.command == "env":
            print("export CODEX_HOME=%s" % shlex.quote(str(session_home(root))))
            print("export CODEX_ACCOUNT_SLOT=%s" % shlex.quote(args.slot))
            return 0
        if args.command == "resume":
            if args.slot:
                state = load_state(root)
                state["active"] = args.slot
                save_state(root, state)
                os.environ["CODEX_ACCOUNT_SLOT"] = args.slot
            return run_codex(root, ["resume", args.session] if args.session else ["resume", "--last"])
        if args.command in ("run", "exec"):
            arguments = args.arguments
            if arguments[:1] == ["--"]:
                arguments = arguments[1:]
            return run_codex(root, arguments)
        if args.command == "current":
            print(load_state(root)["active"])
            return 0
        command_parser.print_help()
        return 0
    except KeyboardInterrupt:
        return 130
    except (SwitcherError, OSError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
