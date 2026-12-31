"""Acesso ao OneDrive pela API do Microsoft Graph.

Login por código de dispositivo (device code): o painel mostra um código,
a pessoa confirma em microsoft.com/devicelogin e o token fica guardado em
dados/token_cache.json. Nenhuma senha passa pelo aplicativo.

Regra de segurança: nenhum método deste módulo apaga ou sobrescreve nada —
envios e cópias usam conflictBehavior=fail (se já existe, dá erro).
"""

import json
import os
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

import msal
import requests

import caminhos

GRAPH = "https://graph.microsoft.com/v1.0"
_PEDACO_ENVIO = 32 * 327680  # 10 MiB, múltiplo exigido de 320 KiB
_LIMITE_ENVIO_SIMPLES = 4 * 1024 * 1024


class ErroGraph(RuntimeError):
    pass


class Graph:
    def __init__(self, config: dict, pasta_dados: Path):
        self._client_id = (config.get("client_id") or "").strip()
        self._autoridade = "https://login.microsoftonline.com/" + (config.get("tenant") or "organizations")
        self._escopos = config.get("escopos") or ["Files.ReadWrite.All", "User.Read"]
        pasta_dados.mkdir(parents=True, exist_ok=True)
        self._cache_arquivo = pasta_dados / "token_cache.json"
        self._cache = msal.SerializableTokenCache()
        if self._cache_arquivo.exists():
            try:
                self._cache.deserialize(self._cache_arquivo.read_text())
            except Exception:
                # cofre de login ilegível (ex.: escrita dupla de duas janelas):
                # segue desconectado em vez de derrubar o aplicativo
                print("[aviso] cache de login ilegível — conecte de novo no painel",
                      flush=True)
        self._app = None
        self._fluxo = None
        self._usuario = None
        self._local = threading.local()
        # freio global do 429: quando a Microsoft manda aguardar, TODAS as
        # frentes aguardam juntas em vez de continuar martelando
        self._freio_ate = 0.0
        self._trava_freio = threading.Lock()
        # o botão Parar aciona isto: acorda quem está dormindo no freio/rede
        self._abortar = threading.Event()

    def abortar_esperas(self):
        """Chamado pelo Parar: as esperas de 429/rede acordam na hora e o
        item em curso termina como erro — parar fica rápido."""
        self._abortar.set()

    def retomar_esperas(self):
        self._abortar.clear()

    def _sessao(self):
        """Uma conexão HTTP reaproveitada por thread (evita abrir TLS a cada arquivo)."""
        s = getattr(self._local, "sessao", None)
        if s is None:
            s = requests.Session()
            self._local.sessao = s
        return s

    # ---------- login ----------

    def _msal(self):
        if not self._client_id:
            raise ErroGraph("client_id não configurado no config.json — veja o README "
                            "(registro do aplicativo no Microsoft Entra).")
        if self._app is None:
            self._app = msal.PublicClientApplication(
                self._client_id, authority=self._autoridade, token_cache=self._cache)
        return self._app

    def _salvar_cache(self):
        if self._cache.has_state_changed:
            # escrita atômica: nunca deixa o cofre pela metade, mesmo com
            # duas janelas ou uma queda no meio da gravação
            temporario = self._cache_arquivo.with_suffix(".tmp")
            temporario.write_text(self._cache.serialize())
            os.replace(temporario, self._cache_arquivo)
            try:
                os.chmod(self._cache_arquivo, 0o600)
            except OSError:
                pass

    def token_silencioso(self):
        app = self._msal()
        contas = app.get_accounts()
        if contas:
            r = app.acquire_token_silent(self._escopos, account=contas[0])
            if r and "access_token" in r:
                self._salvar_cache()
                return r["access_token"]
        return None

    def iniciar_login(self):
        app = self._msal()
        fluxo = app.initiate_device_flow(scopes=self._escopos)
        if "user_code" not in fluxo:
            raise ErroGraph("Falha ao iniciar o login: " + json.dumps(fluxo, ensure_ascii=False))
        registro = {"fluxo": fluxo, "resultado": None}
        self._fluxo = registro

        def esperar():
            registro["resultado"] = app.acquire_token_by_device_flow(fluxo)
            self._salvar_cache()

        threading.Thread(target=esperar, daemon=True).start()
        return {"codigo": fluxo["user_code"], "endereco": fluxo["verification_uri"]}

    def estado_login(self):
        try:
            token = self.token_silencioso()
        except ErroGraph as e:
            return {"conectado": False, "erro": str(e)}
        if token:
            if not self._usuario:
                r = self._req_token("GET", "/me?$select=displayName,userPrincipalName", token)
                if r.ok:
                    d = r.json()
                    self._usuario = d.get("displayName") or d.get("userPrincipalName")
            return {"conectado": True, "usuario": self._usuario}
        f = self._fluxo
        if f and f["resultado"] is None:
            return {"conectado": False,
                    "aguardando": {"codigo": f["fluxo"]["user_code"],
                                   "endereco": f["fluxo"]["verification_uri"]}}
        if f and f["resultado"] is not None and "access_token" not in f["resultado"]:
            return {"conectado": False,
                    "erro": f["resultado"].get("error_description", "falha no login")}
        return {"conectado": False}

    # ---------- requisições ----------

    def _req(self, metodo, url, headers=None, **kw):
        token = self.token_silencioso()
        if not token:
            raise ErroGraph("Não conectado ao Microsoft 365 — faça o login no painel.")
        return self._req_token(metodo, url, token, headers=headers, **kw)

    def _req_token(self, metodo, url, token, headers=None, **kw):
        if url.startswith("/"):
            url = GRAPH + url
        cab = {"Authorization": "Bearer " + token}
        if headers:
            cab.update(headers)
        tempo = kw.pop("timeout", 300)
        r = None
        for tentativa in range(10):
            if self._abortar.is_set():
                break
            pausa = self._freio_ate - time.time()
            if pausa > 0 and self._abortar.wait(min(pausa, 120)):
                break
            try:
                r = self._sessao().request(metodo, url, headers=cab, timeout=tempo, **kw)
            except requests.RequestException:
                # queda momentânea de rede: espera e tenta de novo
                if self._abortar.wait(5):
                    break
                continue
            if r.status_code in (429, 502, 503, 504):
                try:
                    espera = int(r.headers.get("Retry-After", "0") or 0)
                except ValueError:
                    espera = 0
                # sem Retry-After, espera crescente: 5, 10, 15... até 60s
                espera = max(espera, min(5 * (tentativa + 1), 60))
                with self._trava_freio:
                    self._freio_ate = max(self._freio_ate, time.time() + espera)
                continue
            return r
        if r is None:
            raise ErroGraph("sem resposta da rede após várias tentativas — "
                            "verifique a internet; o item fica para a próxima análise")
        return r

    @staticmethod
    def _item(caminho, sufixo=""):
        caminho = (caminho or "").strip("/")
        if not caminho:
            return "/me/drive/root" + sufixo
        base = "/me/drive/root:/" + quote(caminho, safe="/")
        return base + ":" + sufixo if sufixo else base

    @staticmethod
    def _erro(r, contexto):
        try:
            e = r.json().get("error", {})
            detalhe = e.get("message", "")
            codigo = e.get("code", "")
            interno = (e.get("innerError") or {})
            interno_txt = " ".join(f"{k}={v}" for k, v in interno.items()
                                   if k not in ("date", "request-id",
                                                "client-request-id"))
            if codigo:
                detalhe = f"{codigo}: {detalhe}"
            if interno_txt:
                detalhe += f" [{interno_txt}]"
        except Exception:
            detalhe = r.text[:300]
        return ErroGraph(f"{contexto}: HTTP {r.status_code} — {detalhe}")

    # ---------- leitura ----------

    def listar(self, caminho):
        url = self._item(caminho, "/children"
                         "?$top=500&$select=name,size,folder,file,lastModifiedDateTime,id,parentReference")
        itens = []
        while url:
            r = self._req("GET", url)
            if r.status_code == 404:
                raise ErroGraph(f"Pasta não encontrada no OneDrive: /{(caminho or '').strip('/')}")
            if not r.ok:
                raise self._erro(r, f"Falha ao listar /{caminho}")
            dados = r.json()
            itens += dados.get("value", [])
            url = dados.get("@odata.nextLink")
        return itens

    def varrer(self, caminho, cancelado=None, progresso=None, paralelo=8):
        """Todos os arquivos sob a pasta, sem baixar nada:
        caminho relativo -> {tamanho, hash (QuickXor do servidor), modificado}.
        Lista várias pastas em paralelo (como a varredura local) — acima de
        ~8 frentes a Microsoft freia (429) e o ganho some.
        `cancelado`: função que levanta exceção quando o usuário manda parar;
        `progresso`: função que recebe um dict com o andamento."""
        import queue
        base = (caminho or "").strip("/")
        arquivos = {}
        trava = threading.Lock()
        fila = queue.Queue()
        fila.put("")
        pendencias = {"n": 1}
        acabou = threading.Event()
        erros = []

        def trabalhador():
            while not acabou.is_set():
                try:
                    rel = fila.get(timeout=0.3)
                except queue.Empty:
                    continue
                try:
                    completo = (base + "/" + rel).strip("/")
                    for it in self.listar(completo):
                        rel_filho = (rel + "/" + it["name"]).strip("/")
                        if "folder" in it:
                            with trava:
                                pendencias["n"] += 1
                            fila.put(rel_filho)
                        else:
                            with trava:
                                arquivos[rel_filho] = {
                                    "tamanho": it.get("size", 0),
                                    "hash": ((it.get("file") or {}).get("hashes")
                                             or {}).get("quickXorHash"),
                                    "modificado": it.get("lastModifiedDateTime"),
                                }
                except Exception as e:
                    erros.append(e)
                    acabou.set()
                finally:
                    with trava:
                        pendencias["n"] -= 1
                        if pendencias["n"] == 0:
                            acabou.set()

        gente = [threading.Thread(target=trabalhador, daemon=True)
                 for _ in range(max(1, paralelo))]
        for t in gente:
            t.start()
        try:
            while not acabou.is_set():
                if cancelado:
                    cancelado()
                if progresso:
                    progresso({"fase": "varrendo o OneDrive",
                               "arquivos": len(arquivos),
                               "pastas_na_fila": fila.qsize()})
                acabou.wait(0.5)
        finally:
            acabou.set()
        for t in gente:
            t.join(timeout=5)
        if erros:
            raise erros[0]
        return arquivos

    def metadados(self, caminho):
        r = self._req("GET", self._item(caminho) + "?$select=name,size,file,folder,lastModifiedDateTime")
        if r.status_code == 404:
            return None
        if not r.ok:
            raise self._erro(r, f"Falha ao consultar /{caminho}")
        return r.json()

    # ---------- escrita (nunca sobrescreve) ----------

    @staticmethod
    def nome_nuvem(caminho):
        """O OneDrive recusa nome que começa/termina com espaço ou termina em
        ponto (HTTP 400 Invalid request) — e o Windows aceita. Na SUBIDA, cada
        nível é limpo nas pontas, caracteres invisíveis (controle/formatação,
        ex.: espaço de largura zero) saem e o espaço rígido vira espaço comum."""
        partes = []
        for seg in (caminho or "").split("/"):
            s = seg.replace("\u00a0", " ")
            s = "".join(c for c in s
                        if unicodedata.category(c) not in ("Cc", "Cf", "Co"))
            s = s.strip().rstrip(". ").strip()
            partes.append(s or "_")
        return "/".join(partes)

    @staticmethod
    def _pista_400(r, caminho):
        """Num HTTP 400, diz se o nome tem caracteres invisíveis (e quais)."""
        if r is None or r.status_code != 400:
            return ""
        estranhos = sorted({f"U+{ord(c):04X}" for c in caminho
                            if c == "\u00a0"
                            or unicodedata.category(c) in ("Cc", "Cf", "Co")})
        if estranhos:
            return f" — caracteres invisíveis no nome: {', '.join(estranhos)}"
        return " — nenhum caractere invisível no nome; envie este caminho ao Claude"

    def garantir_pasta(self, caminho):
        caminho = (caminho or "").strip("/")
        if not caminho:
            r = self._req("GET", "/me/drive/root")
            if not r.ok:
                raise self._erro(r, "Falha ao abrir a raiz do OneDrive")
            return r.json()
        caminho = self.nome_nuvem(caminho)
        pai = ""
        item = None
        for seg in caminho.split("/"):
            atual = (pai + "/" + seg).strip("/")
            r = self._req("GET", self._item(atual))
            if r.status_code == 404:
                r = self._req("POST", self._item(pai, "/children"),
                              json={"name": seg, "folder": {},
                                    "@microsoft.graph.conflictBehavior": "fail"})
                if r.status_code == 409:
                    r = self._req("GET", self._item(atual))
            if not r.ok:
                raise self._erro(r, f"Falha ao criar a pasta /{atual}")
            item = r.json()
            pai = atual
        return item

    def enviar(self, caminho_local, caminho_nuvem):
        destino = self.nome_nuvem(caminho_nuvem.strip("/"))
        if len(destino) > 380:
            raise ErroGraph(
                f"caminho na nuvem com {len(destino)} caracteres — o OneDrive "
                f"aceita até ~400; encurte as pastas: /{destino[:120]}...")
        caminho_local = caminhos.longo(caminho_local)
        tamanho = os.path.getsize(caminho_local)
        if tamanho <= _LIMITE_ENVIO_SIMPLES:
            with open(caminho_local, "rb") as f:
                dados = f.read()
            r = self._req("PUT",
                          self._item(destino, "/content?@microsoft.graph.conflictBehavior=fail"),
                          headers={"Content-Type": "application/octet-stream"}, data=dados)
            if r.status_code == 409:
                raise ErroGraph(f"Já existe no OneDrive (nada foi sobrescrito): /{destino}")
            if not r.ok:
                raise self._erro(r, f"Falha no envio de /{destino}"
                                 + self._pista_400(r, caminho_nuvem))
            return r.json()
        r = self._req("POST", self._item(destino, "/createUploadSession"),
                      json={"item": {"@microsoft.graph.conflictBehavior": "fail"}})
        if r.status_code == 409:
            raise ErroGraph(f"Já existe no OneDrive (nada foi sobrescrito): /{destino}")
        if not r.ok:
            raise self._erro(r, f"Falha ao abrir sessão de envio de /{destino}")
        url = r.json()["uploadUrl"]
        enviado = 0
        with open(caminho_local, "rb") as f:
            while enviado < tamanho:
                dados = f.read(_PEDACO_ENVIO)
                cab = {"Content-Range": f"bytes {enviado}-{enviado + len(dados) - 1}/{tamanho}"}
                r = None
                for tentativa in range(5):
                    if self._abortar.is_set():
                        raise ErroGraph(f"envio de /{destino} interrompido a pedido — "
                                        "o item fica para a próxima análise")
                    try:
                        r = self._sessao().put(url, data=dados, timeout=900, headers=cab)
                    except requests.RequestException:
                        if self._abortar.wait(5):
                            break
                        continue
                    if r.status_code in (429, 502, 503, 504):
                        try:
                            espera = int(r.headers.get("Retry-After", "3"))
                        except ValueError:
                            espera = 3
                        if self._abortar.wait(max(espera, 1)):
                            break
                        continue
                    break
                if r is None:
                    raise ErroGraph(f"sem resposta da rede no envio de /{destino} — "
                                    "o item fica para a próxima análise")
                if r.status_code not in (200, 201, 202):
                    raise self._erro(r, f"Falha no envio de /{destino} (byte {enviado})")
                enviado += len(dados)
        return r.json()

    def baixar(self, caminho_nuvem, destino_local):
        destino_local = caminhos.longo(destino_local)
        if os.path.exists(destino_local):
            raise ErroGraph(f"Já existe no destino (nada foi sobrescrito): {destino_local}")
        r = self._req("GET", self._item(caminho_nuvem, "/content"), stream=True)
        if not r.ok:
            raise self._erro(r, f"Falha ao baixar /{caminho_nuvem}")
        pasta = os.path.dirname(destino_local)
        if pasta:
            os.makedirs(pasta, exist_ok=True)
        with open(destino_local, "wb") as f:
            for parte in r.iter_content(512 * 1024):
                f.write(parte)

    def copiar_nuvem(self, origem, pasta_destino):
        destino = self.garantir_pasta(pasta_destino)
        drive_id = (destino.get("parentReference") or {}).get("driveId")
        if not drive_id:
            r = self._req("GET", "/me/drive?$select=id")
            drive_id = r.json().get("id")
        r = self._req("POST", self._item(origem, "/copy"),
                      json={"parentReference": {"driveId": drive_id, "id": destino["id"]}})
        if r.status_code != 202:
            raise self._erro(r, f"Falha ao copiar /{origem}")
        monitor = r.headers.get("Location")
        prazo = time.time() + 600
        while monitor and time.time() < prazo:
            m = requests.get(monitor, timeout=60)
            if m.ok:
                estado = m.json()
                if estado.get("status") == "completed":
                    return
                if estado.get("status") == "failed":
                    erro = (estado.get("error") or {}).get("message", "erro desconhecido")
                    raise ErroGraph(f"Cópia de /{origem} falhou: {erro}")
            time.sleep(2)
        raise ErroGraph(f"Tempo esgotado ao copiar /{origem}")
