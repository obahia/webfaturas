"""Sessão Playwright com o Portal das Finanças → Faturas e Recibos (SIRE).

Fonte: Faturas e Recibos › Consultar (a área das faturas-recibo "ATSIRE"),
que guarda o PDF original de cada documento (botão "Imprimir").

Endpoints (descobertos na página Angular /recibos/portal/consultar):
  lista: GET /recibos/api/obtemDocumentosV2?modoConsulta=Adquirente&nifAdquirente=<NIF da sessão>
         &dataEmissaoInicio=AAAA-MM-DD&dataEmissaoFim=AAAA-MM-DD&tipoPesquisa=1
         &offset=<registo>&tableSize=<n>        (máx. 800 docs por pesquisa: maxDocs)
  PDF:   GET /recibos/portal/imprimirV2/<nifPrestador>/<userId>/<numeroUnico, 1.º "/"→"-">/normal

Todas as chamadas a esta classe têm de ser feitas sempre na MESMA thread
(a API síncrona do Playwright está presa à thread onde foi iniciada).
"""
from __future__ import annotations

import csv
import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode, urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

PORTAL_URL = "https://www.portaldasfinancas.gov.pt/"
RECIBOS_HOST = "irs.portaldasfinancas.gov.pt"
RECIBOS = f"https://{RECIBOS_HOST}/recibos"
CONSULT_URL = f"{RECIBOS}/portal/consultar"
LIST_URL = f"{RECIBOS}/api/obtemDocumentosV2"
PAGE_SIZE = 100

# modoConsulta do Portal. "other_*" = a outra parte do documento (vai no nome do ficheiro).
KINDS = {
    "adquirente": {
        "label": "Bens ou Serviços Adquiridos (recebidas)",
        "mode": "Adquirente",
        "nif_param": "nifAdquirente",
        "other_nif": "nifPrestadorServicos",
        "other_name": "nomePrestador",
    },
    "prestador": {
        "label": "Bens ou Serviços Prestados (emitidas)",
        "mode": "Prestador",
        "nif_param": "nifPrestadorServicos",
        "other_nif": "nifAdquirente",
        "other_name": "nomeAdquirente",
    },
}

# Domínios que só se veem depois de autenticado.
LOGGED_HOSTS = {"sitfiscal.portaldasfinancas.gov.pt", RECIBOS_HOST}
LOGIN_HOST_HINT = "acesso.gov.pt"

CSV_FIELDS = [
    "dataEmissao", "dataPrestacaoServico", "numeroUnico", "tipoDocumento", "situacao",
    "nifPrestadorServicos", "nomePrestador", "nifAdquirente", "nomeAdquirente",
    "valorBase", "valorIVA", "valorIRS", "valorImpostoSelo", "valorTotalCImpostos",
    "importanciaRecebida", "codAtcud", "userId", "numDocumento",
]


class NotLoggedIn(RuntimeError):
    pass


class SyncCancelled(RuntimeError):
    pass


def app_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    path = base / "WebFaturas"
    path.mkdir(parents=True, exist_ok=True)
    return path


def profile_dir() -> Path:
    """Perfil próprio da app (não mexe no perfil normal do Chrome do utilizador)."""
    path = app_data_dir() / "chrome-profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_output_dir() -> Path:
    return Path.home() / "Documents" / "WebFaturas"


def _safe(text, limit: int = 60) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str("" if text is None else text)).strip(" ._")
    text = re.sub(r"\s+", " ", text)
    return text[:limit].strip(" ._") or "sem_nome"


def _first(row: dict, *keys, default=""):
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return default


def _month_chunks(start: date, end: date):
    current = start
    while current <= end:
        next_month = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
        yield current, min(next_month - timedelta(days=1), end)
        current = next_month


_JS_ESCAPE_SAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789@*_+-./")


def _js_escape(text: str) -> str:
    """Réplica do escape() do JavaScript (não é igual a urllib.quote: ~ e não-ASCII diferem)."""
    out = []
    for ch in text:
        code = ord(ch)
        if ch in _JS_ESCAPE_SAFE:
            out.append(ch)
        elif code < 256:
            out.append(f"%{code:02X}")
        else:
            out.append(f"%u{code:04X}")
    return "".join(out)


def pdf_url(row: dict) -> str:
    """Igual ao imprimirV2() da página: só o 1.º '/' do numeroUnico passa a '-',
    e o resto é codificado como o escape() do JavaScript."""
    numero = str(row["numeroUnico"]).replace("/", "-", 1)
    return (f"{RECIBOS}/portal/imprimirV2/{row['nifPrestadorServicos']}/{row['userId']}/"
            f"{_js_escape(numero)}/normal")


def _decode_json(raw: bytes, content_type: str):
    """Usa o charset do cabeçalho; se faltar ou falhar, tenta UTF-8 e depois cp1252
    (outras áreas do Portal respondem em ISO-8859-1)."""
    match = re.search(r"charset=([\w.-]+)", content_type, re.I)
    candidates = ([match.group(1)] if match else []) + ["utf-8", "cp1252"]
    for enc in candidates:
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, LookupError):
            continue
    return json.loads(raw.decode("latin-1"))  # latin-1 descodifica qualquer byte


class PortalSession:
    def __init__(self):
        self._playwright = None
        self.context = None
        self.page = None

    # ------------------------------------------------------------------ browser
    @property
    def is_open(self) -> bool:
        return self.context is not None

    def _alive(self) -> bool:
        """Faz uma chamada real ao driver. A API síncrona do Playwright só processa
        eventos (navegações, fecho da janela) durante chamadas destas; sem isto
        page.url e context.pages ficam desatualizados."""
        if not self.context:
            return False
        try:
            self.context.cookies()
        except Exception:
            self.close()
            return False
        if not self.context:  # o evento 'close' acabou de ser processado
            self.close()
            return False
        return True

    def open(self):
        if self._alive():
            try:
                page = self.context.pages[0] if self.context.pages else self.context.new_page()
                page.bring_to_front()
                return page
            except Exception:
                # O utilizador fechou a janela do Chromium: recomeçar.
                self.close()

        if not self._playwright:
            self._playwright = sync_playwright().start()

        try:
            # Usa o Google Chrome instalado no PC: nada para descarregar, o .exe é só um ficheiro.
            self.context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir()),
                channel="chrome",
                headless=False,
                accept_downloads=True,
                no_viewport=True,  # janela normal, redimensionável
            )
        except Exception as exc:
            # Não deixar o node.exe do Playwright vivo depois de uma falha.
            try:
                self._playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            self._playwright = None
            msg = str(exc).lower()
            if "is not found" in msg or "executable doesn't exist" in msg:
                raise RuntimeError(
                    "O Google Chrome não está instalado neste computador.\n"
                    "Instala-o em https://www.google.com/chrome/ e abre o WebFaturas outra vez."
                ) from exc
            # Perfil já usado por outro Chrome do WebFaturas: o Chrome novo passa a vez ao antigo e sai.
            if "existing browser session" in msg or "has been closed" in msg or "already in use" in msg:
                raise RuntimeError(
                    "O WebFaturas já tem uma janela do Chrome aberta. Fecha essa janela (ou a outra "
                    "cópia do WebFaturas) e clica em 'Abrir Portal das Finanças'."
                ) from exc
            raise
        self.context.on("close", lambda _ctx: self._on_context_closed())
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        try:
            # Vai direto à consulta: o login pedido é já o de Faturas e Recibos.
            self.page.goto(CONSULT_URL, wait_until="domcontentloaded", timeout=60000)
        except PlaywrightTimeout:
            pass  # o navegador está aberto; o utilizador pode recarregar à mão
        return self.page

    def _on_context_closed(self):
        self.context = None
        self.page = None

    def close(self):
        if self.context:
            try:
                self.context.close()
            except Exception:
                pass
            self.context = None
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        self.page = None

    def is_logged_in(self) -> bool:
        """Heurística: alguma aba está numa área que exige login."""
        if not self._alive():
            return False
        try:
            return any(urlparse(p.url).hostname in LOGGED_HOSTS for p in self.context.pages)
        except Exception:
            return False

    def set_window_state(self, state: str, page=None) -> None:
        """Minimiza ('minimized') ou volta a mostrar ('normal') a janela do Chrome,
        via protocolo de debug do Chrome. Falhas aqui nunca param a sincronização."""
        if not self._alive():
            return
        try:
            page = page or (self.context.pages[0] if self.context.pages else None)
            if page is None:
                return
            cdp = self.context.new_cdp_session(page)
            try:
                window_id = cdp.send("Browser.getWindowForTarget")["windowId"]
                cdp.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": state}})
            finally:
                cdp.detach()
            if state == "normal":
                page.bring_to_front()
        except Exception:  # noqa: BLE001 — cosmético
            pass

    def show_login(self) -> None:
        """Sessão perdida: mostra o Chrome e leva-o à página de login. Assim a deteção
        de login (pelo endereço) só volta a dar 'logado' depois de um login novo."""
        if not self._alive():
            return
        page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.set_window_state("normal", page)
        try:
            page.goto(CONSULT_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------ Faturas e Recibos
    def _enter_recibos(self):
        """Abre Consultar numa aba nova (faz o SSO do acesso.gov.pt) e lê o NIF
        da sessão no cabeçalho ('NIF: 123456789'), que a API exige."""
        if not self._alive():
            raise NotLoggedIn("O navegador não está aberto. Clica em 'Abrir Portal das Finanças'.")
        tab = self.context.new_page()
        try:
            tab.goto(CONSULT_URL, wait_until="domcontentloaded", timeout=60000)
            try:
                tab.wait_for_url(re.compile(rf"^https://{re.escape(RECIBOS_HOST)}/recibos/"), timeout=30000)
                tab.wait_for_selector("text=/NIF:\\s*\\d{9}/", timeout=20000)
            except PlaywrightTimeout:
                pass
            if urlparse(tab.url).hostname != RECIBOS_HOST or LOGIN_HOST_HINT in tab.url:
                raise NotLoggedIn("Sessão não autenticada em Faturas e Recibos. Faz login no Portal e tenta outra vez.")
            match = re.search(r"NIF:\s*(\d{9})", tab.inner_text("body"))
            if not match:
                raise NotLoggedIn("Não consegui ler o NIF da sessão na página de Faturas e Recibos.")
            return tab, match.group(1)
        except Exception:
            try:
                tab.close()
            except Exception:
                pass
            raise

    def _query(self, tab, kind: str, nif: str, start: date, end: date, offset: int, size: int) -> dict:
        cfg = KINDS[kind]
        params = {
            "dataEmissaoInicio": start.isoformat(),
            "dataEmissaoFim": end.isoformat(),
            "isAutoSearchOn": "on",
            "modoConsulta": cfg["mode"],
            cfg["nif_param"]: nif,
            "offset": offset,
            "tableSize": size,
            "tipoPesquisa": 1,
        }
        resp = tab.request.get(f"{LIST_URL}?{urlencode(params)}", timeout=60000)
        try:
            content_type = resp.headers.get("content-type", "")
            if not resp.ok or "json" not in content_type:
                if _looks_like_login(resp, content_type):
                    raise NotLoggedIn("A sessão expirou. Faz login outra vez e volta a sincronizar.")
                raise RuntimeError(f"Faturas e Recibos respondeu HTTP {resp.status} ({content_type or 'sem tipo'}).")
            data = _decode_json(resp.body(), content_type)
        finally:
            resp.dispose()
        if not isinstance(data, dict):
            raise RuntimeError(f"Resposta inesperada do Portal: {str(data)[:200]}")
        if not data.get("success"):
            raise RuntimeError(f"O Portal recusou o pedido: {data.get('errorMessage') or data.get('fieldErrors')}")
        return data

    def _collect(self, tab, kind, nif, start, end, log, cancelled) -> list[dict]:
        """Junta todas as páginas de um intervalo. Se passar do limite do Portal
        (maxDocs, 800), parte o intervalo ao meio."""
        if cancelled():
            raise SyncCancelled()
        first = self._query(tab, kind, nif, start, end, 0, PAGE_SIZE)
        total = int(first.get("totalDocs") or 0)
        max_docs = int(first.get("maxDocs") or 0)
        if max_docs and total >= max_docs and start < end:
            middle = start + (end - start) // 2
            log(f"  {total} documentos de {start:%d/%m} a {end:%d/%m}: a dividir o período…")
            return (self._collect(tab, kind, nif, start, middle, log, cancelled)
                    + self._collect(tab, kind, nif, middle + timedelta(days=1), end, log, cancelled))
        if max_docs and total >= max_docs:
            log(f"  AVISO: {start:%d/%m/%Y} tem {total} documentos (limite do Portal {max_docs}); podem faltar alguns.")

        rows = list(first.get("listaDocumentos") or [])
        # O Portal não devolve mais do que maxDocs; pedir além disso dá erro.
        wanted = min(total, max_docs) if max_docs else total
        while len(rows) < wanted:
            if cancelled():
                raise SyncCancelled()
            page = self._query(tab, kind, nif, start, end, len(rows), PAGE_SIZE)
            batch = page.get("listaDocumentos") or []
            if not batch:
                break
            rows.extend(batch)
        return rows

    def list_invoices(
        self, kind: str, start: date, end: date, log: Callable[[str], None],
        cancelled: Callable[[], bool] = lambda: False,
    ) -> list[dict]:
        tab, nif = self._enter_recibos()
        # A aba nova pode ter trazido o Chrome para a frente: voltar a minimizar.
        self.set_window_state("minimized", tab)
        try:
            log(f"NIF da sessão: {nif[:3]}******")
            rows: list[dict] = []
            seen = set()
            for chunk_start, chunk_end in _month_chunks(start, end):
                log(f"A pedir lista {chunk_start:%d/%m/%Y} – {chunk_end:%d/%m/%Y}…")
                chunk = self._collect(tab, kind, nif, chunk_start, chunk_end, log, cancelled)
                for row in chunk:
                    key = (row.get("nifPrestadorServicos"), row.get("userId"), row.get("numeroUnico"))
                    if None in key or "" in key:
                        rows.append(row)  # sem identificador completo: não deduplicar
                    elif key not in seen:
                        seen.add(key)
                        rows.append(row)
                log(f"  {len(chunk)} documento(s).")
            return rows
        finally:
            try:
                tab.close()
            except Exception:  # noqa: BLE001 — não esconder o erro original
                pass

    def download_pdfs(
        self,
        kind: str,
        rows: list[dict],
        out_dir: Path,
        log: Callable[[str], None],
        progress: Callable[[int, int], None],
        cancelled: Callable[[], bool],
    ) -> dict:
        """Descarrega o PDF original de cada documento (o mesmo do botão Imprimir)."""
        if not self._alive():
            raise NotLoggedIn("O navegador foi fechado.")
        out_dir.mkdir(parents=True, exist_ok=True)
        root = out_dir.resolve()
        cfg = KINDS[kind]
        stats = {"novos": 0, "existentes": 0, "erros": 0}
        request = self.context.request  # partilha os cookies da sessão

        total = len(rows)
        for i, row in enumerate(rows, start=1):
            if cancelled():
                raise SyncCancelled()
            progress(i - 1, total)

            data_emissao = str(_first(row, "dataEmissao"))[:10]
            numero = str(_first(row, "numeroUnico", default=row.get("numDocumento", "")))
            other_nif = _first(row, cfg["other_nif"])
            other_name = _first(row, cfg["other_name"])
            anulado = "anul" in str(row.get("situacao", "")).lower()

            # Dados vêm do servidor: tudo o que entra no caminho é sanitizado.
            year = data_emissao[:4] if data_emissao[:4].isdigit() else "sem_data"
            year_dir = out_dir / year
            stem = (f"{_safe(data_emissao, 10)}_{_safe(other_nif, 20)}_"
                    f"{_safe(other_name, 40)}_{_safe(numero.replace('/', '-'), 40)}")
            if anulado:
                stem += "_ANULADO"
            target = year_dir / f"{stem}.pdf"
            if not target.resolve().is_relative_to(root):
                stats["erros"] += 1
                log(f"  Caminho inválido ignorado: {stem}")
                continue
            if target.exists():
                stats["existentes"] += 1
                continue
            # userId é 0 em muitas contas (e o Portal aceita /0/): só None ou "" é que falta.
            if any(row.get(k) in (None, "") for k in ("numeroUnico", "userId", "nifPrestadorServicos")):
                stats["erros"] += 1
                log(f"  Documento sem dados para PDF ignorado: {numero}")
                continue

            try:
                resp = request.get(pdf_url(row), timeout=60000)
                try:
                    ctype = resp.headers.get("content-type", "")
                    if resp.ok and "pdf" in ctype.lower():
                        body = resp.body()
                    else:
                        body = b""
                    if not body.startswith(b"%PDF-"):
                        if _looks_like_login(resp, ctype):
                            raise NotLoggedIn("A sessão expirou a meio. Faz login outra vez e volta a "
                                              "sincronizar (os PDFs já descarregados ficam).")
                        raise RuntimeError(f"HTTP {resp.status}, {ctype or 'sem tipo'}")
                finally:
                    resp.dispose()
                year_dir.mkdir(parents=True, exist_ok=True)
                _write_atomic(target, body)
            except NotLoggedIn:
                raise
            except Exception as exc:  # noqa: BLE001
                if not self._alive():
                    raise NotLoggedIn("O navegador foi fechado a meio. Os PDFs já descarregados ficam.")
                stats["erros"] += 1
                log(f"  ERRO no PDF de {numero}: {exc}")
                continue

            stats["novos"] += 1
            log(f"  ✓ {target.name}")
            time.sleep(0.2)  # não martelar o servidor da AT
        progress(total, total)
        return stats


def _looks_like_login(resp, content_type: str) -> bool:
    """Sessão perdida = 401/403, redirecionado para o acesso.gov.pt, ou página HTML
    de login. Outros erros (500, 'documento não encontrado') são só desse pedido."""
    if resp.status in (401, 403) or LOGIN_HOST_HINT in (resp.url or ""):
        return True
    if "html" in content_type.lower():
        try:
            return LOGIN_HOST_HINT in resp.text()[:20000]
        except Exception:  # noqa: BLE001
            return False
    return False


def _write_atomic(target: Path, data: bytes) -> None:
    """Escreve para .part e só depois renomeia: um PDF cortado nunca fica com o nome final."""
    part = target.with_name(target.name + ".part")
    try:
        part.write_bytes(data)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)


_CSV_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value):
    """Evita injeção de fórmulas no Excel (nomes de terceiros); números em formato PT."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return f"{value:.2f}".replace(".", ",")
    if isinstance(value, str) and value.startswith(_CSV_FORMULA):
        if re.fullmatch(r"[-+]?\d+([.,]\d+)?", value):
            return value  # número negativo em texto, não é fórmula
        return "'" + value
    return value


def write_index(rows: list[dict], kind: str, out_dir: Path) -> Path:
    """Guarda a lista crua (JSON) e um CSV para Excel com as colunas principais."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    data_dir = out_dir / "_dados"
    data_dir.mkdir(exist_ok=True)
    (data_dir / f"{kind}_{stamp}.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    csv_path = out_dir / f"resumo_{kind}_{stamp}.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _csv_cell(row.get(k, "")) for k in CSV_FIELDS})
    return csv_path
