"""Organizador de Documentos — painel local (http://localhost:8765).

Regras fixas: analisar é sempre só-leitura; executar só acontece depois do
botão Aprovar no painel; nada é apagado nem sobrescrito, nunca.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

import estado as estado_mod
import graph as graph_mod
import situacoes

VERSAO = "0.21.4"

AQUI = Path(__file__).resolve().parent
PASTA_DADOS = AQUI / "dados"

PADRAO = {
    "client_id": "",
    "tenant": "organizations",
    "porta": 8765,
    "transferencias_paralelas": 32,
    "leituras_paralelas": 16,
    "envio": {"pasta_local": "F:\\Artecon Recibo\\RESTORE",
              "pasta_onedrive": "Artecon Recibo/RESTORE",
              "conferir_conteudo": True},
    "comparacao": {"pasta_a": "", "pasta_b": "", "direcao": "ambas",
                   "pasta_corrigido": "", "conferir_conteudo": True},
    "notas": {"origem": "", "destino": "", "anos": 6,
              "formato_destino": "{ano}/{mes:02d}",
              "arquivo_empresas": "",
              "apoio_no_nome": ["relatorio", "resumo", "listagem", "totais",
                                "movimento", "conferencia", "reducao"]},
}


def carregar_config():
    arquivo = AQUI / "config.json"
    config = json.loads(json.dumps(PADRAO))
    if arquivo.exists():
        lido = json.loads(arquivo.read_text(encoding="utf-8"))
        for chave, valor in lido.items():
            if isinstance(valor, dict) and isinstance(config.get(chave), dict):
                config[chave].update(valor)
            else:
                config[chave] = valor
    else:
        arquivo.write_text(json.dumps(PADRAO, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Criado {arquivo} — preencha o client_id (veja o README).")
    return config


config = carregar_config()
app = Flask(__name__)
# No Windows, os processos que leem as notas reimportam este módulo
# (como "__mp_main__"): eles não podem abrir o banco nem o login
_PROCESSO_DE_LEITURA = __name__ == "__mp_main__"
db = None if _PROCESSO_DE_LEITURA else estado_mod.Estado(PASTA_DADOS / "organizador.sqlite3")
nuvem = None if _PROCESSO_DE_LEITURA else graph_mod.Graph(config, PASTA_DADOS)


@app.get("/")
def pagina():
    return send_from_directory(AQUI / "static", "index.html")


@app.get("/api/config")
def api_config():
    resposta = {k: config[k] for k in ("envio", "comparacao", "notas")}
    resposta["versao"] = VERSAO
    return jsonify(resposta)


@app.get("/api/login/estado")
def api_login_estado():
    return jsonify(nuvem.estado_login())


@app.post("/api/login/iniciar")
def api_login_iniciar():
    try:
        return jsonify(nuvem.iniciar_login())
    except graph_mod.ErroGraph as e:
        return jsonify({"erro": str(e)}), 400


# relatórios em andamento: rid -> threading.Event (pedido de parada) e dict de progresso
cancelamentos = {}
andamentos = {}


def _analise(rid, situacao, params, evento, auto_executar=False):
    def checar():
        if evento.is_set():
            raise situacoes.AnaliseCancelada()

    def informar(dados):
        andamentos[rid] = dados

    try:
        if situacao == "envio":
            linhas = [l.strip() for l in (params["pasta_local"] or "").splitlines() if l.strip()]
            if len(linhas) > 1:
                resumo, itens = situacoes.analisar_envio_varias(
                    nuvem, linhas, params["pasta_onedrive"],
                    bool(params.get("conferir_conteudo", True)),
                    cancelado=checar, progresso=informar)
            else:
                resumo, itens = situacoes.analisar_envio(
                    nuvem, linhas[0], params["pasta_onedrive"],
                    bool(params.get("conferir_conteudo", True)),
                    cancelado=checar, progresso=informar)
        elif situacao == "comparacao":
            conf_emp = None
            if bool(params.get("conferir_empresa")):
                arquivo_empresas = ((params.get("arquivo_empresas") or "").strip()
                                    or (config["notas"].get("arquivo_empresas") or "").strip()
                                    or "empresas.txt")
                caminho_lista = Path(arquivo_empresas)
                if not caminho_lista.is_absolute():
                    caminho_lista = AQUI / caminho_lista
                if not caminho_lista.exists():
                    raise ValueError(f"lista de empresas não encontrada: {caminho_lista}")
                conf_emp = {
                    "entradas": situacoes.carregar_empresas_detalhado(str(caminho_lista)),
                    "cache": estado_mod.CacheVereditos(PASTA_DADOS / "cache_vereditos.sqlite3")}
            if (params.get("pasta_corrigido") or "").strip():
                # A é a fonte dos arquivos; B é a referência (dita as pastas)
                if bool(params.get("por_empresa")):
                    resumo, itens = situacoes.analisar_corrigido_por_empresa(
                        nuvem, params["pasta_a"], params["pasta_b"],
                        params["pasta_corrigido"].strip(),
                        bool(params.get("conferir_conteudo", True)),
                        cancelado=checar, progresso=informar,
                        emitir=lambda parciais: db.adicionar_itens(rid, parciais),
                        levar_pastas_novas=bool(params.get("levar_pastas_novas")),
                        conferir_empresa=conf_emp)
                else:
                    resumo, itens = situacoes.analisar_corrigido(
                        nuvem, params["pasta_a"], params["pasta_b"],
                        params["pasta_corrigido"].strip(),
                        bool(params.get("conferir_conteudo", True)),
                        cancelado=checar, progresso=informar,
                        levar_pastas_novas=bool(params.get("levar_pastas_novas")),
                        conferir_empresa=conf_emp)
            else:
                resumo, itens = situacoes.analisar_comparacao(
                    nuvem, params["pasta_a"], params["pasta_b"],
                    params.get("direcao", "ambas"),
                    bool(params.get("conferir_conteudo", True)),
                    cancelado=checar, progresso=informar)
        elif situacao == "notas":
            filtro_docs = None
            arquivo_empresas = (params.get("arquivo_empresas") or "").strip()
            if arquivo_empresas:
                caminho_lista = Path(arquivo_empresas)
                if not caminho_lista.is_absolute():
                    caminho_lista = AQUI / caminho_lista
                if not caminho_lista.exists():
                    raise ValueError(f"lista de empresas não encontrada: {caminho_lista}")
                lista = situacoes.carregar_lista_empresas(caminho_lista)
                if not lista["documentos"] and not lista["nomes"]:
                    raise ValueError("a lista de empresas está vazia ou ilegível")
                filtro_docs = lista
            cache = estado_mod.CachePeriodos(PASTA_DADOS / "cache_periodos.sqlite3")
            try:
                resumo, itens = situacoes.analisar_notas(
                    nuvem, params["origem"], params["destino"],
                    int(params.get("anos", 6)),
                    params.get("formato_destino") or "{ano}/{mes:02d}",
                    cancelado=checar, progresso=informar,
                    conferir_arquivo=bool(params.get("conferir_arquivo", False)),
                    cache_periodos=cache,
                    leituras_paralelas=int(config.get("leituras_paralelas", 16)),
                    palavras_apoio=config["notas"].get("apoio_no_nome"),
                    emitir=lambda parciais: db.adicionar_itens(rid, parciais),
                    filtro_docs=(filtro_docs or {}).get("documentos"),
                    filtro_nomes=(filtro_docs or {}).get("nomes"),
                    casar_por_cnpj=bool(params.get("casar_por_cnpj", True)))
            finally:
                cache.fechar()
        else:
            raise ValueError("situação desconhecida: " + situacao)
        db.concluir_analise(rid, resumo, itens)
        if auto_executar and not evento.is_set() and db.aprovar(rid):
            _execucao(rid, evento)
            return
    except situacoes.AnaliseCancelada:
        db.cancelar_registro(rid)
    except Exception as e:
        db.falhar(rid, e)
    finally:
        cancelamentos.pop(rid, None)
        andamentos.pop(rid, None)


@app.post("/api/analisar")
def api_analisar():
    corpo = request.get_json(force=True)
    situacao = corpo.get("situacao")
    params = corpo.get("params") or {}
    obrigatorios = {"envio": ("pasta_local", "pasta_onedrive"),
                    "comparacao": ("pasta_a", "pasta_b"),
                    "notas": ("origem", "destino")}
    if situacao not in obrigatorios:
        return jsonify({"erro": "situação inválida"}), 400
    faltam = [c for c in obrigatorios[situacao] if not (params.get(c) or "").strip()]
    if faltam:
        return jsonify({"erro": "preencha: " + ", ".join(faltam)}), 400
    # guarda os campos usados: na próxima vez o formulário volta preenchido
    try:
        config[situacao].update(params)
        (AQUI / "config.json").write_text(
            json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    rid = _iniciar_analise(situacao, params, bool(corpo.get("auto_executar")))
    return jsonify({"relatorio": rid})


def _iniciar_analise(situacao, params, auto_executar):
    params = dict(params)
    params["_auto"] = bool(auto_executar)   # lembrado para a retomada automática
    nuvem.retomar_esperas()   # trabalho novo: o "parar" anterior não vale mais
    rid = db.novo_relatorio(situacao, params)
    evento = threading.Event()
    cancelamentos[rid] = evento
    threading.Thread(target=_analise,
                     args=(rid, situacao, params, evento, bool(auto_executar)),
                     daemon=True).start()
    return rid


def _retomar_interrompidos(pendentes):
    """Trabalhos que morreram no meio (queda, travamento, reinício) são
    relançados sozinhos na partida; quem já estava executando segue executando."""
    for situacao, params, estava_executando in pendentes:
        auto = bool(params.get("_auto")) or estava_executando
        rid = _iniciar_analise(situacao, params, auto)
        print(f"[retomada] {situacao} relançada automaticamente"
              f" (relatório #{rid}{', executa sozinha' if auto else ''})", flush=True)


def _execucao(rid, evento):
    rel = db.obter(rid)
    plano = [i for i in rel["itens"]
             if i["status"] == "planejado"
             and i["acao"] in ("enviar", "copiar", "criar_pasta")]
    # acima de ~20 a Microsoft costuma frear (429); o app re-tenta sozinho,
    # mas o ganho real tende a sumir — meça antes de subir mais
    paralelo = max(1, min(64, int(config.get("transferencias_paralelas", 8))))
    inicio = time.time()
    trava = threading.Lock()
    contagem = {"feitos": 0, "erros": 0}
    pendentes_db = []
    trava_db = threading.Lock()   # um escritor por vez: sem "database is locked"

    def anotar(item_id, status, erro=None):
        lote = None
        with trava:
            pendentes_db.append((item_id, status, erro))
            if len(pendentes_db) >= 50:
                lote = pendentes_db[:]
                pendentes_db.clear()
        if lote:
            with trava_db:
                db.atualizar_itens_lote(lote)

    def um_item(item):
        if evento.is_set():
            return
        try:
            if item["acao"] == "enviar":
                situacoes.executar_envio_item(nuvem, item)
            elif item["acao"] == "criar_pasta":
                situacoes.criar_pasta_destino(nuvem, item["destino"])
            else:
                situacoes.copiar_item(nuvem, item["origem"], item["destino"])
            anotar(item["id"], "ok")
        except Exception as e:
            with trava:
                contagem["erros"] += 1
            anotar(item["id"], "erro", e)
        finally:
            with trava:
                contagem["feitos"] += 1
                andamentos[rid] = {
                    "fase": f"executando as cópias/envios ({paralelo} em paralelo)",
                    "feitos": contagem["feitos"], "total": len(plano),
                    "inicio_fase": inicio}

    with ThreadPoolExecutor(max_workers=paralelo) as executor:
        list(executor.map(um_item, plano))
    if pendentes_db:
        db.atualizar_itens_lote(pendentes_db)

    if evento.is_set():
        db.cancelar_registro(rid)
    else:
        db.concluir_execucao(rid, contagem["erros"])
    cancelamentos.pop(rid, None)
    andamentos.pop(rid, None)


@app.post("/api/relatorio/<int:rid>/aprovar")
def api_aprovar(rid):
    if not db.aprovar(rid):
        return jsonify({"erro": "este relatório não está pendente de aprovação"}), 409
    nuvem.retomar_esperas()
    evento = threading.Event()
    cancelamentos[rid] = evento
    threading.Thread(target=_execucao, args=(rid, evento), daemon=True).start()
    return jsonify({"ok": True})


@app.post("/api/relatorio/<int:rid>/repetir_erros")
def api_repetir_erros(rid):
    """Re-executa somente as linhas que deram erro — sem reanalisar tudo."""
    n = db.reabrir_erros(rid)
    if not n:
        return jsonify({"erro": "este relatório não tem erros para repetir"}), 409
    nuvem.retomar_esperas()
    evento = threading.Event()
    cancelamentos[rid] = evento
    threading.Thread(target=_execucao, args=(rid, evento), daemon=True).start()
    return jsonify({"ok": True, "repetindo": n})


@app.post("/api/relatorio/<int:rid>/parar")
def api_parar(rid):
    evento = cancelamentos.get(rid)
    if evento:
        evento.set()
        # acorda quem está dormindo nas esperas do freio da Microsoft;
        # rearma sozinho em 15s para não atropelar outro trabalho em curso
        nuvem.abortar_esperas()
        threading.Timer(15, nuvem.retomar_esperas).start()
        return jsonify({"ok": True})
    rel = db.obter(rid)
    if rel and rel["status"] in ("analisando", "executando"):
        # órfão de uma execução anterior do aplicativo
        db.cancelar_registro(rid)
        return jsonify({"ok": True})
    return jsonify({"erro": "não há análise ou execução em andamento neste relatório"}), 409


@app.post("/api/relatorio/<int:rid>/descartar")
def api_descartar(rid):
    if not db.descartar(rid):
        return jsonify({"erro": "este relatório não está pendente de aprovação"}), 409
    return jsonify({"ok": True})


@app.post("/api/relatorio/<int:rid>/excluir")
def api_excluir(rid):
    if not db.excluir(rid):
        return jsonify({"erro": "relatório em andamento (use Parar antes) ou inexistente"}), 409
    return jsonify({"ok": True})


@app.get("/api/relatorios")
def api_relatorios():
    return jsonify(db.listar_relatorios())


@app.get("/api/relatorio/<int:rid>")
def api_relatorio(rid):
    rel = db.obter(rid, limite_itens=200)
    if not rel:
        return jsonify({"erro": "relatório não encontrado"}), 404
    rel["andamento"] = andamentos.get(rid)
    return jsonify(rel)


if __name__ == "__main__":
    pendentes_de_retomada = db.interrompidos_para_retomada()
    db.marcar_interrompidos()
    if config.get("retomar_automaticamente", True):
        _retomar_interrompidos(pendentes_de_retomada)
    porta = int(config.get("porta", 8765))
    print(f"Organizador de Documentos v{VERSAO} — abra http://localhost:{porta}")
    # host 127.0.0.1: o painel só responde na própria máquina
    app.run(host="127.0.0.1", port=porta, threaded=True)
