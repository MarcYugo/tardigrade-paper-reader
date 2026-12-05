#!/usr/bin/env bash
# 生成本地开发用自签名证书：certs/server.crt + certs/server.key
#
# 用法：
#   ./deploy/gen_dev_cert.sh              # 在 agent_comm_service/ 下执行本脚本
#   TLS_CN=paper.local ./deploy/gen_dev_cert.sh
#
# 生产请换成正式证书（并把 CA 交给客户端配 `ca_file`）；certs/ 已在 .gitignore 里。
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p certs
if [[ -f certs/server.crt && -f certs/server.key ]]; then
  echo "certs/server.crt 已存在，跳过（要重新生成请先删掉这两个文件）"
  exit 0
fi
CN="${TLS_CN:-localhost}"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 365 \
  -keyout certs/server.key -out certs/server.crt \
  -subj "/CN=${CN}" \
  -addext "subjectAltName=DNS:${CN},DNS:localhost,IP:127.0.0.1"
chmod 600 certs/server.key
echo "已生成 certs/server.crt 与 certs/server.key"
echo "验证协商组（需 OpenSSL >= 3.5 才会出现 ML-KEM）："
echo "  openssl s_client -connect 127.0.0.1:8090 -groups X25519MLKEM768 -tls1_3 </dev/null | grep -i group"
