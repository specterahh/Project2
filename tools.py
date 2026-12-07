"""工作区读写，以及按允许范围抓取公开链接。

助手只能碰 workspace 里面的相对路径。抓取只接受本次任务里写明的
http(s) 地址，或环境变量 FETCH_ALLOWLIST 里的公开地址。
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import os
import re
import socket
import ssl
from pathlib import Path
from urllib.parse import urljoin, urlsplit

MAX_READ_BYTES = 100_000
MAX_MODEL_CHARS = 8_000
MAX_FETCH_BYTES = 200_000


class ToolError(Exception):
    def __init__(self, message: str, written: list[str] | None = None):
        super().__init__(message)
        self.written = list(written or [])


def resolve(workspace: Path, rel: str) -> Path:
    raw = (rel or "").strip().replace("\\", "/")
    if not raw or raw == ".":
        raise ToolError("请给出工作区内的相对路径。")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ToolError("只能使用工作区内的相对路径。")
    parts = Path(raw).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise ToolError("路径不能跳出工作区。")
    root = workspace.resolve()
    target = (root / raw).resolve()
    if target != root and root not in target.parents:
        raise ToolError("路径不在工作区内。")
    _reject_sensitive(target.relative_to(root))
    return target


def relative(workspace: Path, target: Path) -> str:
    return target.resolve().relative_to(workspace.resolve()).as_posix()


def _reject_sensitive(rel: Path) -> None:
    blocked = {".env", ".git", ".ssh", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
    for part in rel.parts:
        lower = part.lower()
        if part in blocked or lower in blocked or lower.endswith((".pem", ".key")):
            raise ToolError("这个文件不交给助手读写。")


def list_files(workspace: Path, subdir: str = "") -> str:
    base = resolve(workspace, subdir) if subdir else workspace.resolve()
    if not base.exists():
        raise ToolError("没有这个目录。")
    if not base.is_dir():
        raise ToolError("这不是目录。")
    root = workspace.resolve()
    lines: list[str] = []
    for path in sorted(base.rglob("*")):
        try:
            rel = path.resolve().relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        if not path.is_file():
            continue
        try:
            _reject_sensitive(rel)
        except ToolError:
            continue
        lines.append(f"{rel.as_posix()}  ({path.stat().st_size} 字节)")
        if len(lines) >= 200:
            lines.append("只列出前 200 个。")
            break
    return "\n".join(lines)


def read_file(workspace: Path, rel: str) -> str:
    target = resolve(workspace, rel)
    if not target.is_file():
        raise ToolError(f"没有这个文件：{rel}")
    if target.suffix.lower() in {".docx", ".xlsx", ".pdf"}:
        import office_files

        try:
            return office_files.read_for_model(target, relative(workspace, target))
        except office_files.OfficeError as exc:
            raise ToolError(str(exc)) from exc
    size = target.stat().st_size
    if size > MAX_READ_BYTES:
        raise ToolError("文件超过 100KB，助手不读。")
    data = target.read_bytes()
    if b"\x00" in data:
        raise ToolError("这不是文本文件。")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError("文件不是 UTF-8 文本。") from exc
    header = f"文件 {relative(workspace, target)}，共 {len(text)} 字。\n"
    body = text
    if len(body) > MAX_MODEL_CHARS:
        body = body[:MAX_MODEL_CHARS] + f"\n… 后面省略了，全文 {len(text)} 字。"
    return header + body


def write_bytes(workspace: Path, rel: str, data: bytes) -> str:
    """把已经生成好的字节原样写入。确认框里看到的那一份，就写这一份。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ToolError("没有可写入的内容。")
    target = resolve(workspace, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(bytes(data))
        temporary.replace(target)
    except OSError as exc:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
        raise ToolError(f"没有写进去：{exc}") from exc
    return relative(workspace, target)


def write_file(workspace: Path, rel: str, content: str, also_docx: bool = False) -> list[str]:
    if not str(content or "").strip():
        raise ToolError("内容是空的，没有写入。")
    if len(content) > 200_000:
        raise ToolError("内容超过 20 万字，没有写入。")
    target = resolve(workspace, rel)
    if target.suffix.lower() in {".docx", ".xlsx", ".pdf"}:
        import office_files

        try:
            artifact = office_files.build(target.suffix.lower(), content, None)
        except office_files.OfficeError as exc:
            raise ToolError(str(exc)) from exc
        return [write_bytes(workspace, rel, artifact.data)]

    target.parent.mkdir(parents=True, exist_ok=True)
    # 按确认时的字符串原样落盘。用二进制写，避免 Windows 文本模式把换行改掉。
    target.write_bytes(content.encode("utf-8"))
    written = [relative(workspace, target)]
    if not also_docx:
        return written

    docx_rel = Path(rel).with_suffix(".docx").as_posix()
    docx_target = resolve(workspace, docx_rel)
    try:
        markdown_to_docx(content, docx_target)
    except ToolError as exc:
        raise ToolError(f"Markdown 已写入 {written[0]}。Word 没有生成：{exc}", written) from exc
    except Exception as exc:
        raise ToolError(f"Markdown 已写入 {written[0]}。Word 没有生成：{exc}", written) from exc
    written.append(relative(workspace, docx_target))
    return written


def markdown_to_docx(content: str, target: Path) -> None:
    import office_files

    try:
        data = office_files.build_docx_bytes(content)
    except office_files.OfficeError as exc:
        raise ToolError(str(exc)) from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(target)
    except OSError as exc:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
        raise ToolError(f"Word 没有生成：{exc}") from exc


def fetch_url(url: str, user_text: str, allowlist: str) -> str:
    current = check_fetch_url(url, user_text, allowlist)
    seen = {normalize_url(current)}
    for _hop in range(3):
        status, headers, data = _http_get(current)
        if status in {301, 302, 303, 307, 308}:
            location = headers.get("location")
            if not location:
                raise ToolError("链接发生跳转，但没有目标地址。")
            nxt = urljoin(current, location)
            _ensure_redirect(nxt, current, user_text, allowlist)
            marker = normalize_url(nxt)
            if marker in seen:
                raise ToolError("链接跳转成了环，已停止。")
            seen.add(marker)
            current = nxt
            continue
        if status != 200:
            raise ToolError(f"链接返回 {status}，没有取到正文。")
        return _body_to_text(headers, data)
    raise ToolError("跳转次数太多，已停止。")


def check_fetch_url(url: str, user_text: str, allowlist: str) -> str:
    raw = (url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"}:
        raise ToolError("只打开 http 或 https 链接。")
    if parts.username or parts.password:
        raise ToolError("链接里不能带账号密码。")
    host = parts.hostname
    if not host:
        raise ToolError("链接没有主机名。")
    if not url_is_permitted(raw, user_text, allowlist):
        raise ToolError("这个链接不在本次任务里，也不在允许名单中。助手不会自己去搜别的地址。")
    if not host_is_public(host):
        raise ToolError("这个地址指向本机或内网，不能抓。")
    return raw


def _ensure_redirect(new_url: str, previous: str, user_text: str, allowlist: str) -> None:
    prev_host = _bare_host(urlsplit(previous).hostname or "")
    new_host = _bare_host(urlsplit(new_url).hostname or "")
    try:
        if new_host and new_host == prev_host:
            check_fetch_url(new_url, user_text + "\n" + new_url, allowlist)
            return
        check_fetch_url(new_url, user_text, allowlist)
    except ToolError as exc:
        if new_host != prev_host:
            raise ToolError("跳转到了另一个站点，已停止。助手不会顺着链接继续抓。") from exc
        raise


def _bare_host(host: str) -> str:
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        return host[4:]
    return host


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    return parts._replace(fragment="").geturl().rstrip("/")


def urls_in_text(text: str) -> list[str]:
    return re.findall(r"https?://[^\s<>'\"，。）)]+", text or "")


def url_is_permitted(url: str, user_text: str, allowlist: str) -> bool:
    target = normalize_url(url)
    for found in urls_in_text(user_text):
        if normalize_url(found) == target:
            return True
    host = (urlsplit(url).hostname or "").lower()
    for item in (allowlist or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "://" in item:
            allowed = normalize_url(item)
            if target == allowed or target.startswith(allowed + "/"):
                return True
        elif host == item.lower():
            return True
    return False


def host_is_public(host: str) -> bool:
    try:
        _public_ips(host)
    except ToolError:
        return False
    return True


def first_public_ip(host: str) -> str:
    return _public_ips(host)[0]


def _public_ips(host: str) -> list[str]:
    cleaned = (host or "").strip().lower().rstrip(".")
    if (
        not cleaned
        or cleaned in {"localhost", "localhost.localdomain"}
        or cleaned.endswith((".local", ".internal", ".localhost"))
    ):
        raise ToolError("这个地址指向本机或内网，不能抓。")
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        ip = None
    if ip is not None:
        if not _ip_ok(ip):
            raise ToolError("这个地址指向本机或内网，不能抓。")
        return [cleaned]
    try:
        infos = socket.getaddrinfo(cleaned, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ToolError("没有解析到这个域名。") from exc
    found: list[str] = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not _ip_ok(address):
            raise ToolError("这个地址指向本机或内网，不能抓。")
        found.append(str(address))
    if not found:
        raise ToolError("没有解析到这个域名。")
    return found


def _ip_ok(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return True


def _http_get(url: str) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    ip = first_public_ip(host)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    try:
        sock = socket.create_connection((ip, port), timeout=8)
        if parts.scheme == "https":
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=host)
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=8, context=context)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=8)
        conn.sock = sock
        conn.request(
            "GET",
            path,
            headers={
                "User-Agent": "WorkBuddyDemo/0.1",
                "Accept": "text/html,text/plain,application/json,application/xml;q=0.9",
                "Host": host if parts.port is None else f"{host}:{parts.port}",
            },
        )
        response = conn.getresponse()
        status = response.status
        headers = {key.lower(): value for key, value in response.getheaders()}
        if status in {301, 302, 303, 307, 308}:
            response.read(2048)
            conn.close()
            return status, headers, b""
        data = response.read(MAX_FETCH_BYTES + 1)
        conn.close()
        return status, headers, data
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"没有打开这个链接：{exc}") from exc


def _body_to_text(headers: dict[str, str], data: bytes) -> str:
    clipped = len(data) > MAX_FETCH_BYTES
    if clipped:
        data = data[:MAX_FETCH_BYTES]
    ctype_full = headers.get("content-type", "")
    ctype = ctype_full.split(";", 1)[0].strip().lower()
    textual = ctype.startswith("text/") or ctype in {"", "application/json", "application/xml", "application/xhtml+xml"}
    if not textual:
        raise ToolError(f"这个链接不是文本（{ctype}），没有抓正文。")
    if b"\x00" in data:
        raise ToolError("这个链接不是文本，没有抓正文。")
    charset = "utf-8"
    match = re.search(r"charset=([\w.-]+)", ctype_full, re.I)
    if match:
        charset = match.group(1)
    try:
        text = data.decode(charset, errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    if "html" in ctype or "<html" in text[:800].lower() or "<body" in text[:800].lower():
        text = html_to_text(text)
    text = text.strip()
    if not text:
        raise ToolError("页面上没有读到正文。")
    if len(text) > MAX_MODEL_CHARS:
        text = text[:MAX_MODEL_CHARS] + "\n… 后面省略了。"
    elif clipped:
        text += "\n… 页面太大，只取了前面一部分。"
    return text


def html_to_text(raw: str) -> str:
    text = re.sub(r"(?is)<!--.*?-->", " ", raw)
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = text.replace("\r", "")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
