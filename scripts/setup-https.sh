#!/bin/bash
# CC Desk: chạy ở https://<tên>/ thay cho http://127.0.0.1:8765
#
#   sudo bash scripts/setup-https.sh                   # tên mặc định: myclaudecode
#   sudo bash scripts/setup-https.sh claude.test       # tên khác
#   sudo bash scripts/setup-https.sh --uninstall       # gỡ sạch
#   bash scripts/setup-https.sh --certs-only DIR [tên] # chỉ tạo chứng chỉ vào DIR (không sudo, dùng cho test)
#
# Script làm 3 việc, đều gỡ được bằng --uninstall:
#   1. Thêm "127.0.0.1 <tên>" vào /etc/hosts (sao lưu /etc/hosts.ccdesk.bak).
#   2. Tạo CA riêng cho máy + chứng chỉ cho <tên>, tin cậy CA trong System keychain.
#      CA bị giới hạn (nameConstraints) chỉ hợp lệ cho đúng <tên> và 127.0.0.1, khoá bí mật của CA bị XOÁ ngay
#      sau khi ký, nên kể cả lộ file cũng không dùng CA này giả mạo trang khác được.
#   3. Lưu chứng chỉ vào ~/.ccdesk/tls (quyền 700). app.py thấy thư mục này thì tự chạy HTTPS.
set -euo pipefail

CA_CN="CC Desk Local CA"
MARK="# cc-desk"

make_certs() {  # make_certs <thư mục đích> <tên>
  local out=$1 name=$2 work
  work=$(mktemp -d)
  printf '%s\n' \
    "[req]" "distinguished_name = dn" "prompt = no" "x509_extensions = v3_ca" \
    "[dn]" "CN = $CA_CN" "O = CC Desk (local only)" \
    "[v3_ca]" \
    "basicConstraints = critical, CA:true, pathlen:0" \
    "keyUsage = critical, keyCertSign, cRLSign" \
    "nameConstraints = critical, permitted;DNS:$name, permitted;IP:127.0.0.1/255.255.255.255" \
    "subjectKeyIdentifier = hash" > "$work/ca.cnf"
  printf '%s\n' \
    "basicConstraints = critical, CA:false" \
    "keyUsage = critical, digitalSignature, keyEncipherment" \
    "extendedKeyUsage = serverAuth" \
    "subjectAltName = DNS:$name, IP:127.0.0.1" \
    "subjectKeyIdentifier = hash" \
    "authorityKeyIdentifier = keyid" > "$work/leaf.cnf"
  openssl ecparam -name prime256v1 -genkey -noout -out "$work/ca.key"
  openssl req -x509 -new -key "$work/ca.key" -sha256 -days 3650 -config "$work/ca.cnf" -out "$work/ca.pem"
  openssl ecparam -name prime256v1 -genkey -noout -out "$work/key.pem"
  openssl req -new -key "$work/key.pem" -subj "/CN=$name" -out "$work/leaf.csr"
  openssl x509 -req -in "$work/leaf.csr" -CA "$work/ca.pem" -CAkey "$work/ca.key" -CAcreateserial \
    -sha256 -days 825 -extfile "$work/leaf.cnf" -out "$work/cert.pem" 2>/dev/null
  mkdir -p "$out"
  cp "$work/cert.pem" "$work/key.pem" "$work/ca.pem" "$out/"
  echo "$name" > "$out/name"
  rm -rf "$work"   # xoá luôn ca.key: muốn gia hạn thì chạy lại script
}

valid_name() {
  if ! [[ "$1" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$ ]]; then
    echo "Tên không hợp lệ: $1 (chỉ chữ thường, số, dấu - và .)" >&2; exit 1
  fi
  case "$1" in
    *.local) echo "Không dùng đuôi .local: macOS dành cho Bonjour, sẽ chậm/lỗi phân giải." >&2; exit 1 ;;
    localhost|*.localhost) echo "*.localhost không cần script này." >&2; exit 1 ;;
  esac
}

if [[ "${1:-}" == "--certs-only" ]]; then
  [[ -n "${2:-}" ]] || { echo "Dùng: $0 --certs-only DIR [tên]" >&2; exit 1; }
  NAME=$(echo "${3:-myclaudecode}" | tr '[:upper:]' '[:lower:]'); valid_name "$NAME"
  make_certs "$2" "$NAME"
  echo "✓ Đã tạo chứng chỉ cho $NAME trong $2"
  exit 0
fi

if [[ $EUID -ne 0 || -z "${SUDO_USER:-}" ]]; then
  echo "Chạy bằng sudo từ tài khoản của anh: sudo bash $0 ${*:-}" >&2
  exit 1
fi
USER_HOME=$(dscl . -read "/Users/$SUDO_USER" NFSHomeDirectory | awk '{print $2}')
TLS_DIR="$USER_HOME/.ccdesk/tls"

flush_dns() { dscacheutil -flushcache 2>/dev/null || true; killall -HUP mDNSResponder 2>/dev/null || true; }

remove_hosts() {
  if grep -q "$MARK" /etc/hosts; then
    cp /etc/hosts /etc/hosts.ccdesk.bak
    grep -v "$MARK" /etc/hosts.ccdesk.bak > /etc/hosts
  fi
}

remove_ca() {
  while security find-certificate -c "$CA_CN" /Library/Keychains/System.keychain >/dev/null 2>&1; do
    security delete-certificate -c "$CA_CN" /Library/Keychains/System.keychain >/dev/null
  done
}

if [[ "${1:-}" == "--uninstall" ]]; then
  remove_hosts
  remove_ca
  rm -rf "$TLS_DIR"
  flush_dns
  echo "✓ Đã gỡ: dòng '$MARK' trong /etc/hosts, \"$CA_CN\" trong keychain, $TLS_DIR"
  exit 0
fi

NAME=$(echo "${1:-myclaudecode}" | tr '[:upper:]' '[:lower:]'); valid_name "$NAME"

# 1. /etc/hosts
remove_hosts
cp /etc/hosts /etc/hosts.ccdesk.bak
printf '127.0.0.1\t%s\t%s\n' "$NAME" "$MARK" >> /etc/hosts
flush_dns

# 2. CA + chứng chỉ, tin cậy CA
remove_ca
rm -rf "$TLS_DIR"
make_certs "$TLS_DIR" "$NAME"
security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain "$TLS_DIR/ca.pem"

# 3. trả quyền cho tài khoản của anh
chown -R "$SUDO_USER" "$USER_HOME/.ccdesk"
chmod 700 "$USER_HOME/.ccdesk" "$TLS_DIR"
chmod 600 "$TLS_DIR"/*

echo
echo "✓ Xong. Tắt app (Ctrl+C) rồi chạy lại: python3 app.py"
echo "  Mở: https://$NAME/"
echo "  Gỡ: sudo bash $0 --uninstall"
