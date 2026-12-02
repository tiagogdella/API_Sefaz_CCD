# ---- build stage ----
FROM python:3.10-slim AS builder
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libxml2-dev \
    libxmlsec1-dev \
    libssl-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --user --no-cache-dir -r requirements.txt

# ---- runtime stage ----
FROM python:3.10-slim
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libxml2 \
    libxmlsec1 \
    libxmlsec1-openssl \
    libssl3 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /root/.local /root/.local
ENV PATH=/root/.local/bin:$PATH

COPY app ./app
COPY openssl_legacy.cnf ./
ENV OPENSSL_CONF=/app/openssl_legacy.cnf

# www.nfe.fazenda.gov.br (NFeRecepcaoEvento4 - manifestacao) passou a usar Let's Encrypt
# com a raiz "ISRG Root YR" (a partir de 19/10/2026), que ainda nao esta no certifi
# (conferido ate certifi 2026.11.20). Monta um bundle = certifi + Root YR.
# Pode remover quando o certifi incluir a Root YR.
COPY ca/isrg-root-yr.pem ./ca/
RUN cat "$(python -c 'import certifi; print(certifi.where())')" ca/isrg-root-yr.pem > ca/ca-bundle.pem
ENV REQUESTS_CA_BUNDLE=/app/ca/ca-bundle.pem

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
