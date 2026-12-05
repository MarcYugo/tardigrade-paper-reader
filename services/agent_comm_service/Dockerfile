# Debian trixie 自带 OpenSSL 3.5，TLS 1.3 默认首选组就是 X25519MLKEM768；
# 旧的 `-slim`（bookworm）是 OpenSSL 3.0，只有经典组，混合密钥交换无法生效。
FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# openssl CLI 仅用于运维验证：
#   openssl s_client -connect 127.0.0.1:8090 -groups X25519MLKEM768 -tls1_3
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt --index-url https://pypi.tuna.tsinghua.edu.cn/simple

COPY . .

EXPOSE 8090

CMD ["python", "run_service.py"]
