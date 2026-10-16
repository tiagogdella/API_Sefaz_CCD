import requests
import requests_pkcs12
import re
import base64
import gzip
import logging

from app.services import rate_limiter
from app.core.config import settings, CertificateProfile
from app.core.logging_config import log_event

URL = "https://www1.nfe.fazenda.gov.br/NFeDistribuicaoDFe/NFeDistribuicaoDFe.asmx"
VERSION = "1.01"
_C_STAT_PATTERN = re.compile(r"<cStat>(\d+)</cStat>")
_X_MOTIVO_PATTERN = re.compile(r"<xMotivo>(.*?)</xMotivo>")
_DOC_ZIP_PATTERN = re.compile(r"<docZip[^>]*>(.*?)</docZip>", re.DOTALL)
logger = logging.getLogger("sefaz_client")


class SefazError(Exception):
    """Connection/network error, or an unexpected/failed response from SEFAZ."""


class SefazNotFoundError(SefazError):
    """cStat=137/640/217 — document not found for this specific CNPJ. Safe to try another certificate."""


def _build_envelope(access_key: str, profile: CertificateProfile) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">
    <soap12:Body>
        <nfeDistDFeInteresse xmlns="http://www.portalfiscal.inf.br/nfe/wsdl/NFeDistribuicaoDFe">
      <nfeDadosMsg>
        <distDFeInt xmlns="http://www.portalfiscal.inf.br/nfe" versao="{VERSION}">
          <tpAmb>{settings.tp_amb}</tpAmb>
          <cUFAutor>{profile.uf_autor}</cUFAutor>
          <CNPJ>{profile.cnpj}</CNPJ>
          <consChNFe>
            <chNFe>{access_key}</chNFe>
          </consChNFe>
        </distDFeInt>
      </nfeDadosMsg>
    </nfeDistDFeInteresse>
  </soap12:Body>
</soap12:Envelope>"""


def query_by_access_key(access_key: str, profile: CertificateProfile) -> str:
    envelope = _build_envelope(access_key, profile)
    headers = {"Content-type": "application/soap+xml; charset=utf-8"}

    try:
        resp = requests_pkcs12.post(
            URL,
            data=envelope.encode("utf-8"),
            pkcs12_filename=profile.cert_path,
            pkcs12_password=profile.cert_password,
            headers=headers,
            timeout=30,
        )
    except (requests.exceptions.RequestException, FileNotFoundError, ValueError) as e:
        raise SefazError(f"Connection error with SEFAZ: {e}") from e

    return resp.text


def parse_status(xml_response: str) -> tuple[str, str]:
    c_stat_match = _C_STAT_PATTERN.search(xml_response)
    x_motivo_match = _X_MOTIVO_PATTERN.search(xml_response)

    if not c_stat_match or not x_motivo_match:
        raise SefazError("Could not parse cStat/xMotivo from SEFAZ response")

    return c_stat_match.group(1), x_motivo_match.group(1)


def extract_documents(xml_response: str) -> list[str]:
    encoded_documents = _DOC_ZIP_PATTERN.findall(xml_response)
    documents = []
    for encoded in encoded_documents:
        compressed = base64.b64decode(encoded)
        documents.append(gzip.decompress(compressed).decode("utf-8"))
    return documents


def get_full_document(access_key: str, profile: CertificateProfile) -> str:
    from app.services import manifestacao

    rate_limiter.check_cooldown(profile.cnpj, access_key)

    raw_response = query_by_access_key(access_key, profile)
    c_stat, x_motivo = parse_status(raw_response)
    log_event(logger, logging.INFO, "sefaz query result", access_key=access_key, profile=profile.name, c_stat=c_stat)

    if c_stat != "138":
        rate_limiter.register_not_found(profile.cnpj, access_key)
        if c_stat in ("137", "640", "217"):
            raise SefazNotFoundError(x_motivo)
        raise SefazError(f"Unexpected cStat {c_stat}: {x_motivo}")

    documents = extract_documents(raw_response)
    if not documents:
        raise SefazError("cStat 138 but docZip was empty")

    document = documents[0]

    if document.lstrip().startswith("<resNFe"):
        log_event(logger, logging.INFO, "sending manifestacao", access_key=access_key, profile=profile.name)
        try:
            manifestacao.send_awareness_event(access_key, profile)
        except manifestacao.AwarenessEventExpiredError as e:
            # Prazo de 10 dias da Ciencia da Emissao ja passou (Ajuste SINIEF 44/2020) - tenta
            # Confirmacao da Operacao, que tem prazo de 90/180 dias e nao exige Ciencia previa.
            # Confirmado contra producao em 16/10/2026 (ver TODO.md).
            log_event(
                logger, logging.INFO, "ciencia expired, falling back to confirmacao",
                access_key=access_key, profile=profile.name, reason=str(e),
            )
            manifestacao.send_confirmation_event(access_key, profile)

        raw_response = query_by_access_key(access_key, profile)
        c_stat, x_motivo = parse_status(raw_response)
        log_event(logger, logging.INFO, "sefaz query result after manifestacao", access_key=access_key, profile=profile.name, c_stat=c_stat)
        if c_stat != "138":
            raise SefazError(f"Unexpected cStat after manifestacao {c_stat}: {x_motivo}")

        documents = extract_documents(raw_response)
        document = documents[0]

    return document


def get_full_document_any_cnpj(access_key: str) -> tuple[str, str]:
    """Tries each configured certificate until one finds the document. Returns (xml, profile_name)."""
    from app.core.config import get_certificate_profiles

    last_error = None

    for profile in get_certificate_profiles():
        try:
            document = get_full_document(access_key, profile)
            return document, profile.name
        except (SefazNotFoundError, rate_limiter.RateLimitError) as e:
            log_event(logger, logging.INFO, "skipping profile, trying next", access_key=access_key, profile=profile.name, reason=str(e))
            last_error = e
            continue

    log_event(logger, logging.WARNING, "access key not found for any cnpj", access_key=access_key)
    if isinstance(last_error, rate_limiter.RateLimitError):
        raise last_error
    raise SefazNotFoundError(f"Access key {access_key} not found for any configured CNPJ")
