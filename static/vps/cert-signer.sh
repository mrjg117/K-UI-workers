#!/bin/sh
# ==========================================
# KUI 共享证书签发节点（acme.sh DNS-01 / Cloudflare）
# 仅部署在面板指定的签发节点，CF_TOKEN 只落这一台机器
# 用法：
#   sh cert-signer.sh issue <cert_id> <domain1,domain2,...>
#   sh cert-signer.sh renew [cert_id]
# 环境变量：CF_TOKEN（必填，CF DNS 编辑权限）、CF_ACCOUNT_ID（可选）、ACME_EMAIL（可选）
# 面板地址 / IP / Agent Token 自动从同目录 conf.json 读取，也可用 KUI_API/KUI_IP/KUI_TOKEN 覆盖
# ==========================================
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ACME_SH="${ACME_HOME:-$HOME/.acme.sh}/acme.sh"
CERT_DIR="$HERE/certs"
mkdir -p "$CERT_DIR"

if [ -f "$HERE/conf.json" ]; then
    eval "$(python3 - "$HERE/conf.json" <<'PY'
import json, shlex, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    d = {}
for env_key, conf_key in (('KUI_API', 'api_url'), ('KUI_IP', 'ip'), ('KUI_TOKEN', 'token')):
    value = d.get(conf_key)
    if value and not __import__('os').environ.get(env_key):
        print(f'export {env_key}={shlex.quote(str(value))}')
PY
)"
fi

: "${KUI_API:?KUI_API is required (or conf.json api_url)}"
: "${KUI_IP:?KUI_IP is required (or conf.json ip)}"
: "${KUI_TOKEN:?KUI_TOKEN is required (or conf.json token)}"
KUI_API=$(printf '%s' "$KUI_API" | sed 's#/$##')

install_acme() {
    if [ -x "$ACME_SH" ]; then return 0; fi
    echo "[cert] installing acme.sh..."
    curl -fsSL https://get.acme.sh | sh -s email="${ACME_EMAIL:-cert@kui.local}"
    [ -x "$ACME_SH" ] || { echo "[cert] acme.sh install failed"; exit 1; }
}

export CF_Token="${CF_TOKEN:?CF_TOKEN is required (Cloudflare DNS edit token)}"
if [ -n "${CF_ACCOUNT_ID:-}" ]; then export CF_Account_ID="$CF_ACCOUNT_ID"; fi

upload() {
    cid="$1"; domains_csv="$2"; cert_file="$3"; key_file="$4"
    not_after=$(openssl x509 -enddate -noout -in "$cert_file" | sed 's/^notAfter=//')
    not_after_ms=$(python3 -c 'import datetime,sys;print(int(datetime.datetime.strptime(sys.argv[1],"%b %d %H:%M:%S %Y %Z").replace(tzinfo=datetime.timezone.utc).timestamp()*1000))' "$not_after")
    payload=$(python3 - "$cid" "$domains_csv" "$cert_file" "$key_file" "$not_after_ms" <<'PY'
import json, sys
print(json.dumps({
    "id": sys.argv[1],
    "domains": [d.strip().lower() for d in sys.argv[2].split(',') if d.strip()],
    "cert": open(sys.argv[3], encoding='utf-8').read(),
    "key": open(sys.argv[4], encoding='utf-8').read(),
    "not_after": int(sys.argv[5])
}))
PY
)
    curl -fsS -X POST \
        -H "Authorization: $KUI_TOKEN" \
        -H 'Content-Type: application/json' \
        --data-binary "$payload" \
        "$KUI_API/api/cert_upload?ip=$KUI_IP"
    echo ""
    echo "[cert] uploaded $cid to panel"
}

issue() {
    cid=$(printf '%s' "${1:-shared}" | tr -cd 'A-Za-z0-9_-')
    domains_csv="${2:-}"
    [ -n "$cid" ] && [ -n "$domains_csv" ] || { echo "usage: issue <cert_id> <domain1,domain2>"; exit 1; }
    install_acme
    args=""; primary=""
    old_ifs=$IFS; IFS=','
    for d in $domains_csv; do
        d=$(printf '%s' "$d" | tr -d ' \t\r\n')
        [ -n "$d" ] || continue
        [ -z "$primary" ] && primary="$d"
        args="$args -d $d"
    done
    IFS=$old_ifs
    [ -n "$primary" ] || { echo "[cert] no valid domain"; exit 1; }
    cert_file="$CERT_DIR/$cid.cert.pem"
    key_file="$CERT_DIR/$cid.key.pem"
    echo "[cert] issuing $cid: $domains_csv"
    # shellcheck disable=SC2086
    "$ACME_SH" --issue --dns dns_cf --server "${ACME_SERVER:-letsencrypt}" --keylength ec-256 $args \
        --cert-file "$cert_file" --key-file "$key_file" --force
    printf '%s\n' "$domains_csv" > "$CERT_DIR/$cid.domains"
    upload "$cid" "$domains_csv" "$cert_file" "$key_file"
}

renew() {
    cid=$(printf '%s' "${1:-shared}" | tr -cd 'A-Za-z0-9_-')
    cert_file="$CERT_DIR/$cid.cert.pem"
    key_file="$CERT_DIR/$cid.key.pem"
    domain_file="$CERT_DIR/$cid.domains"
    [ -f "$cert_file" ] && [ -f "$domain_file" ] || { echo "[cert] no local record for $cid"; exit 1; }
    domains_csv=$(cat "$domain_file")
    install_acme
    primary=$(printf '%s' "$domains_csv" | cut -d, -f1 | tr -d ' \t\r\n')
    args=""; old_ifs=$IFS; IFS=','
    for d in $domains_csv; do
        d=$(printf '%s' "$d" | tr -d ' \t\r\n')
        [ -n "$d" ] && args="$args -d $d"
    done
    IFS=$old_ifs
    echo "[cert] renewing $cid ($primary)"
    "$ACME_SH" --renew -d "$primary" --ecc --force || \
        "$ACME_SH" --issue --dns dns_cf --server "${ACME_SERVER:-letsencrypt}" --keylength ec-256 $args \
            --cert-file "$cert_file" --key-file "$key_file" --force
    upload "$cid" "$domains_csv" "$cert_file" "$key_file"
}

case "${1:-}" in
    issue) issue "${2:-}" "${3:-}" ;;
    renew) renew "${2:-}" ;;
    *) echo "usage: $0 issue <cert_id> <domain1,domain2> | renew [cert_id]"; exit 1 ;;
esac
