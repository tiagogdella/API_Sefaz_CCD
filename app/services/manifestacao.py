import xmlsec
import requests
import requests_pkcs12
import re
import logging

from datetime import datetime
from app.services.sefaz_client import SefazError
from lxml import etree
from app.core.config import settings, CertificateProfile
from app.services.certificate import load_certificate
from app.core.logging_config import log_event

NFE_NS = "http://www.portalfiscal.inf.br/nfe"

# Ciencia da Emissao: prazo de so 10 dias a partir da autorizacao da NF-e (Ajuste SINIEF 44/2020).
# Confirmacao da Operacao: prazo de 90/180 dias (NT 2020.001) - nao precisa de Ciencia antes.
# Confirmado contra producao em 16/10/2026 (ver TODO.md): se a Ciencia for rejeitada por prazo
# vencido (cStat 596), a Confirmacao ainda e aceita e libera o documento completo.
AWARENESS_EVENT_CODE = "210210"
AWARENESS_EVENT_DESC = "Ciencia da Operacao"
CONFIRMATION_EVENT_CODE = "210200"
CONFIRMATION_EVENT_DESC = "Confirmacao da Operacao"

RECEPCAO_EVENTO_URL = "https://www.nfe.fazenda.gov.br/NFeRecepcaoEvento4/NFeRecepcaoEvento4.asmx"
RECEPCAO_EVENTO_NS = "http://www.portalfiscal.inf.br/nfe/wsdl/NFeRecepcaoEvento4"
_C_STAT_PATTERN = re.compile(r"<cStat>(\d+)</cStat>")
_X_MOTIVO_PATTERN = re.compile(r"<xMotivo>(.*?)</xMotivo>")
SUCCESS_CSTAT = "135"
EXPIRED_EVENT_CSTAT = "596"  # "Evento apresentado apos o prazo permitido para o evento"
logger = logging.getLogger("manifestacao")


class AwarenessEventExpiredError(SefazError):
    """cStat 596 ao mandar Ciencia da Emissao - prazo de 10 dias (a partir da autorizacao da
    NF-e) ja passou. Quem chamar isso deve tentar send_confirmation_event em seguida (prazo
    bem maior, 90/180 dias), em vez de desistir."""


def _tag(name: str) -> str:
    return f"{{{NFE_NS}}}{name}"


def _build_event(
    access_key: str, profile: CertificateProfile, event_code: str, event_desc: str, sequence: int = 1
) -> tuple[etree._Element, str]:
    event_id = f"ID{event_code}{access_key}{sequence:02d}"
    event_datetime = datetime.now().astimezone().isoformat(timespec="seconds")

    env_evento = etree.Element(_tag("envEvento"), nsmap={None: NFE_NS})
    env_evento.set("versao", "1.00")

    id_lote = etree.SubElement(env_evento, _tag("idLote"))
    id_lote.text = "1"

    evento = etree.SubElement(env_evento, _tag("evento"))
    evento.set("versao", "1.00")

    inf_evento = etree.SubElement(evento, _tag("infEvento"))
    inf_evento.set("Id", event_id)

    etree.SubElement(inf_evento, _tag("cOrgao")).text = "91"
    etree.SubElement(inf_evento, _tag("tpAmb")).text = settings.tp_amb
    etree.SubElement(inf_evento, _tag("CNPJ")).text = profile.cnpj
    etree.SubElement(inf_evento, _tag("chNFe")).text = access_key
    etree.SubElement(inf_evento, _tag("dhEvento")).text = event_datetime
    etree.SubElement(inf_evento, _tag("tpEvento")).text = event_code
    etree.SubElement(inf_evento, _tag("nSeqEvento")).text = str(sequence)
    etree.SubElement(inf_evento, _tag("verEvento")).text = "1.00"

    det_evento = etree.SubElement(inf_evento, _tag("detEvento"))
    det_evento.set("versao", "1.00")
    etree.SubElement(det_evento, _tag("descEvento")).text = event_desc

    signature_node = xmlsec.template.create(evento, xmlsec.Transform.C14N, xmlsec.Transform.RSA_SHA1)
    evento.append(signature_node)

    reference = xmlsec.template.add_reference(signature_node, xmlsec.Transform.SHA1, uri=f"#{event_id}")
    xmlsec.template.add_transform(reference, xmlsec.Transform.ENVELOPED)
    xmlsec.template.add_transform(reference, xmlsec.Transform.C14N)

    key_info = xmlsec.template.ensure_key_info(signature_node)
    xmlsec.template.add_x509_data(key_info)

    private_key_pem, certificate_pem = load_certificate(profile)

    key = xmlsec.Key.from_memory(private_key_pem, xmlsec.KeyFormat.PEM)
    key.load_cert_from_memory(certificate_pem, xmlsec.KeyFormat.CERT_PEM)

    ctx = xmlsec.SignatureContext()
    ctx.key = key
    xmlsec.tree.add_ids(evento, ["Id"])
    ctx.sign(signature_node)

    return env_evento, event_id


def build_awareness_event(access_key: str, profile: CertificateProfile, sequence: int = 1) -> tuple[etree._Element, str]:
    return _build_event(access_key, profile, AWARENESS_EVENT_CODE, AWARENESS_EVENT_DESC, sequence)


def build_confirmation_event(access_key: str, profile: CertificateProfile, sequence: int = 1) -> tuple[etree._Element, str]:
    return _build_event(access_key, profile, CONFIRMATION_EVENT_CODE, CONFIRMATION_EVENT_DESC, sequence)


def _send_event(
    env_evento: etree._Element, profile: CertificateProfile, access_key: str, event_name: str
) -> tuple[str, str]:
    evento_xml = etree.tostring(env_evento).decode()

    envelope = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">
  <soap12:Header>
    <nfeCabecMsg xmlns="{RECEPCAO_EVENTO_NS}">
      <cUF>{profile.uf_autor}</cUF>
      <versaoDados>1.00</versaoDados>
    </nfeCabecMsg>
  </soap12:Header>
  <soap12:Body>
    <nfeDadosMsg xmlns="{RECEPCAO_EVENTO_NS}">
      {evento_xml}
    </nfeDadosMsg>
  </soap12:Body>
</soap12:Envelope>"""

    headers = {"Content-Type": "application/soap+xml; charset=utf-8"}

    try:
        resp = requests_pkcs12.post(
            RECEPCAO_EVENTO_URL,
            data=envelope.encode("utf-8"),
            pkcs12_filename=profile.cert_path,
            pkcs12_password=profile.cert_password,
            headers=headers,
            timeout=30,
        )
    except requests.exceptions.RequestException as e:
        raise SefazError(f"Connection error with SEFAZ (manifestacao, {event_name}): {e}") from e

    c_stat_matches = _C_STAT_PATTERN.findall(resp.text)
    x_motivo_matches = _X_MOTIVO_PATTERN.findall(resp.text)

    if not c_stat_matches or not x_motivo_matches:
        raise SefazError(
            f"Could not parse cStat/xMotivo from manifestacao response ({event_name}). Raw: {resp.text[:1500]}"
        )

    c_stat = c_stat_matches[-1]
    x_motivo = x_motivo_matches[-1]

    log_event(
        logger, logging.INFO, "manifestacao result",
        access_key=access_key, profile=profile.name, evento=event_name, c_stat=c_stat, x_motivo=x_motivo,
    )

    if c_stat == SUCCESS_CSTAT:
        return c_stat, x_motivo

    if event_name == "ciencia" and c_stat == EXPIRED_EVENT_CSTAT:
        raise AwarenessEventExpiredError(f"Ciencia rejected (cStat={c_stat}): {x_motivo}")

    raise SefazError(f"Manifestacao ({event_name}) rejected or incomplete (cStat={c_stat}): {x_motivo}")


def send_awareness_event(access_key: str, profile: CertificateProfile, sequence: int = 1) -> tuple[str, str]:
    env_evento, _ = build_awareness_event(access_key, profile, sequence)
    return _send_event(env_evento, profile, access_key, "ciencia")


def send_confirmation_event(access_key: str, profile: CertificateProfile, sequence: int = 1) -> tuple[str, str]:
    """Fallback pra quando send_awareness_event falha com AwarenessEventExpiredError (prazo de
    10 dias da Ciencia ja passou). Prazo da Confirmacao e bem maior (90/180 dias), nao exige
    Ciencia prévia - confirmado contra producao em 16/10/2026."""
    env_evento, _ = build_confirmation_event(access_key, profile, sequence)
    return _send_event(env_evento, profile, access_key, "confirmacao")
