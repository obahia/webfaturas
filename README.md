# WebFaturas

Descarrega automaticamente os PDFs de **Portal das Finanças › Faturas e Recibos › Consultar** (faturas-recibo ATSIRE). Só é preciso fazer login na AT; o resto a app faz sozinha.

## Para quem usa

Requisito: **Google Chrome** instalado.

1. Abre `WebFaturas.exe`. Escolhe o tipo, o período e a pasta (já vêm preenchidos).
2. Clica em **Entrar na AT e descarregar**. Abre-se o Chrome na página de login da AT: faz login (NIF + senha do subutilizador).
3. O Chrome minimiza e acompanhas tudo na app. Os PDFs vão para `<pasta>\adquirente\<ano>\` e no fim a pasta abre sozinha.
4. Se a sessão da AT expirar a meio, o Chrome volta a aparecer: faz login outra vez e a app continua.

- 1.ª vez: desde 1 de janeiro do ano atual. Depois: a partir de 7 dias antes da última sincronização sem erros.
- PDFs já descarregados são saltados; podes correr quantas vezes quiseres.
- Documentos anulados ficam com `_ANULADO` no nome. Há também um `resumo_*.csv` para Excel.
- Em "Tipo" podes trocar para **Prestados** (documentos emitidos). Período e pasta também se podem mudar.
- Se algo falhar: `%LOCALAPPDATA%\WebFaturas\webfaturas.log`.

## Para quem desenvolve

```powershell
py -m pip install -r requirements.txt
py run.py
```

Gerar o executável único (fica em `dist\WebFaturas.exe`, é só esse ficheiro que se partilha):

```powershell
.\build_windows.bat
```

### Como funciona

- `src/webfaturas/app.py`: janela (PySide6). O Playwright corre numa `threading.Thread` com fila de comandos (numa `QThread` o Playwright síncrono rebenta com *access violation*).
- `src/webfaturas/browser.py`: abre o Chrome do sistema (`channel="chrome"`, perfil próprio em `%LOCALAPPDATA%\WebFaturas\chrome-profile`) e usa os endpoints da própria página de Faturas e Recibos:
  - lista: `GET /recibos/api/obtemDocumentosV2?modoConsulta=Adquirente&nifAdquirente=<NIF da sessão>&dataEmissaoInicio&dataEmissaoFim&offset&tableSize&tipoPesquisa=1` (máx. 800 por pesquisa; a app pede mês a mês e divide se for preciso);
  - PDF: `GET /recibos/portal/imprimirV2/<nifPrestador>/<userId>/<numeroUnico com o 1.º "/" → "-">/normal`.
- Preferências e data da última sincronização: registo do Windows, `HKCU\Software\WebFaturas`.
