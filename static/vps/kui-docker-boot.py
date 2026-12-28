#!/usr/bin/env python3
"""KUI 非特权 Docker 容器引导器。

由面板下发并以容器非 root 用户执行：
  python3 -c '...exec(urllib.request.urlopen(...).read().decode())'
全部文件只写入容器内 $HOME/.kui，宿主机零写入。
"""
import hashlib
import hmac
import io
import json
import os
import platform
import re
import subprocess
import sys
import tarfile
import urllib.parse
import urllib.request

API_URL = os.environ.get("KUI_API", "").rstrip("/")
VPS_IP = os.environ.get("KUI_IP", "")
TOKEN = os.environ.get("KUI_TOKEN", "")
KUI_HOME = os.path.join(os.path.expanduser("~"), ".kui")
BIN_DIR = os.path.join(KUI_HOME, "bin")
SB_CONF = os.path.join(KUI_HOME, "sing-box", "config.json")
FALLBACK_VERSION = "1.13.14"
FALLBACK_SHA = {
    "linux-amd64-glibc": "aae9172317c61760aae3dafcde889b2e51b7ea590c40d2b3c7ccdeae14b361b6",
    "linux-amd64-musl": "d5b46de6498427bccfeb87dbafcde4dbefdfe35680020d07d286ad915f0bfb34",
    "linux-arm64-glibc": "08d37b2bf12145ec44307333490cecca4c917df054cd8e27a210f8d9cdbe0fd9",
    "linux-arm64-musl": "edec18488af35a93cf8b362063146fdd7b557ef9862710ee77a1f4adb5c70118",
}


def die(msg):
    print("[kui-docker] ❌ " + msg, file=sys.stderr, flush=True)
    sys.exit(1)


def fetch(component, query=""):
    url = f"{API_URL}/api/agent_update?ip={urllib.parse.quote(VPS_IP)}{query}&component={component}"
    req = urllib.request.Request(url, headers={"Authorization": TOKEN, "User-Agent": "KUI-Docker-Boot"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read(), {k.lower(): v for k, v in resp.headers.items()}


def hmac_ok(message, supplied, token=TOKEN):
    expected = hmac.new(token.encode(), message.encode(), hashlib.sha256).hexdigest()
    return bool(supplied) and hmac.compare_digest(expected, supplied.lower())


def verify_component(component, body, headers):
    sha = headers.get("x-agent-sha256", "")
    length = headers.get("x-agent-length", "")
    version = headers.get("x-agent-manifest-version", "")
    mac = headers.get("x-agent-mac", "")
    if version != "1" or str(len(body)) != length or hashlib.sha256(body).hexdigest() != sha:
        return False
    return hmac_ok(f"v1\n{component}\n{sha}\n{length}\n", mac)


def get_signed_component(component):
    body, headers = fetch(component)
    if not verify_component(component, body, headers):
        die(f"{component} 更新清单校验失败")
    return body


def sb_suffix():
    arch = platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        arch = "amd64"
    elif arch in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        die(f"不支持的 CPU 架构: {arch}")
    libc = "musl" if os.path.exists("/etc/alpine-release") else "glibc"
    return f"linux-{arch}-{libc}"


def install_core():
    suffix = sb_suffix()
    version, files = "", {}
    try:
        body, headers = fetch("core-latest")
        sha = headers.get("x-core-sha256", "")
        mac = headers.get("x-core-mac", "")
        if (hashlib.sha256(body).hexdigest() == sha
                and hmac_ok(f"v1\ncore-latest\n{sha}\n", mac)):
            meta = json.loads(body.decode())
            version = meta.get("pinned") or meta.get("latest") or ""
            files = meta.get("files") or {}
    except Exception as exc:
        print(f"[kui-docker] ⚠️ 获取面板内核版本失败: {exc}", file=sys.stderr, flush=True)

    if version and not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        version = ""
    # 下载失败则回退到已知可用版本
    candidates = []
    if version:
        candidates.append((version, files.get(suffix, "")))
    candidates.append((FALLBACK_VERSION, FALLBACK_SHA.get(suffix, "")))

    os.makedirs(BIN_DIR, exist_ok=True)
    for ver, expected_sha in candidates:
        url = f"https://github.com/SagerNet/sing-box/releases/download/v{ver}/sing-box-{ver}-{suffix}.tar.gz"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "KUI-Docker-Boot"})
            with urllib.request.urlopen(req, timeout=180) as resp:
                archive = resp.read()
        except Exception as exc:
            print(f"[kui-docker] ⚠️ 下载 sing-box {ver} 失败: {exc}", file=sys.stderr, flush=True)
            continue
        if expected_sha and hashlib.sha256(archive).hexdigest().lower() != expected_sha.lower():
            print(f"[kui-docker] ⚠️ sing-box {ver} SHA256 不匹配，跳过", file=sys.stderr, flush=True)
            continue
        try:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
                member = next((m for m in tar.getmembers() if m.isfile() and os.path.basename(m.name) == "sing-box"), None)
                if member is None:
                    continue
                data = tar.extractfile(member).read()
        except Exception as exc:
            print(f"[kui-docker] ⚠️ 解包 sing-box {ver} 失败: {exc}", file=sys.stderr, flush=True)
            continue
        dest = os.path.join(BIN_DIR, "sing-box")
        tmp = dest + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755)
        try:
            out = subprocess.run([tmp, "version"], capture_output=True, text=True, timeout=10).stdout
        except Exception:
            out = ""
        if ver not in out:
            os.remove(tmp)
            continue
        os.replace(tmp, dest)
        print(f"[kui-docker] ✅ sing-box {ver} ({suffix}) 已就绪", flush=True)
        return dest
    die("sing-box 内核安装失败（面板版本与回退版本均不可用）")


def main():
    if not API_URL or not VPS_IP or not TOKEN:
        die("缺少 KUI_API / KUI_IP / KUI_TOKEN 环境变量")
    os.makedirs(KUI_HOME, exist_ok=True)
    os.makedirs(os.path.dirname(SB_CONF), exist_ok=True)

    os.chmod(KUI_HOME, 0o700)
    config = {
        "api_url": API_URL + "/api/config",
        "report_url": API_URL + "/api/report",
        "ip": VPS_IP,
        "token": TOKEN,
        "proxy_api": "",
    }
    conf_path = os.path.join(KUI_HOME, "config.json")
    with open(conf_path + ".tmp", "w") as f:
        json.dump(config, f)
    os.chmod(conf_path + ".tmp", 0o600)
    os.replace(conf_path + ".tmp", conf_path)

    if not os.path.exists(SB_CONF):
        with open(SB_CONF, "w") as f:
            json.dump({"log": {"level": "warn"}, "inbounds": [], "outbounds": [{"type": "direct", "tag": "direct"}]}, f)

    core = install_core()
    for component, filename in (("agent", "agent.py"), ("realtime-client", "realtime_client.py")):
        data = get_signed_component(component)
        dest = os.path.join(KUI_HOME, filename)
        with open(dest + ".tmp", "wb") as f:
            f.write(data)
        os.chmod(dest + ".tmp", 0o700)
        os.replace(dest + ".tmp", dest)

    os.environ.update({
        "KUI_CONF_FILE": conf_path,
        "KUI_SINGBOX_CONF": SB_CONF,
        "KUI_CORE_BINARY": core,
        "KUI_USER_MODE": "1",
        "KUI_DOCKER_MODE": "1",
    })
    print("[kui-docker] 🚀 启动 KUI Agent（非特权容器模式）", flush=True)
    os.execv(sys.executable, [sys.executable, os.path.join(KUI_HOME, "agent.py")])


if __name__ == "__main__":
    main()
