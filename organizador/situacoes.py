"""As três situações do Organizador. Toda função `analisar_*` SÓ LÊ e devolve
(resumo, itens); nada é enviado ou copiado sem aprovação no painel.

Caminhos aceitos nos campos de pasta:
  - caminho local comum:            F:\\Artecon Recibo\\RESTORE
  - caminho na nuvem (OneDrive):    onedrive:/Artecon Recibo/RESTORE
  - caminho da pasta sincronizada:  C:\\...\\OneDrive - Artecon Artes Contábeis\\Sub\\Pasta
    (é tratado como nuvem, consultado pela API — não baixa os arquivos
    somente-nuvem do Explorer)
"""

import os
import posixpath
import re
import shutil
import threading
import time
import unicodedata
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date
from pathlib import Path

import caminhos
import quickxor

class AnaliseCancelada(Exception):
    """Interrompida a pedido do usuário, pelo botão Parar do painel."""


MESES_NOMES = {1: "Janeiro", 2: "Fevereiro", 3: "Março", 4: "Abril", 5: "Maio",
               6: "Junho", 7: "Julho", 8: "Agosto", 9: "Setembro", 10: "Outubro",
               11: "Novembro", 12: "Dezembro"}
_MESES = {"jan": 1, "fev": 2, "mar": 3, "abr": 4, "mai": 5, "jun": 6,
          "jul": 7, "ago": 8, "set": 9, "out": 10, "nov": 11, "dez": 12}
_RE_NOME_MES = (r"(jan(?:eiro)?|fev(?:ereiro)?|mar(?:co)?|abr(?:il)?|mai(?:o)?|jun(?:ho)?"
                r"|jul(?:ho)?|ago(?:sto)?|set(?:embro)?|out(?:ubro)?|nov(?:embro)?|dez(?:embro)?)")


# ---------- caminhos: local x nuvem ----------

def classificar(pasta):
    """-> ('local', caminho) ou ('nuvem', caminho_relativo_no_onedrive)."""
    p = (pasta or "").strip().strip('"')
    if p.lower().startswith("local:"):
        return "local", p[len("local:"):].strip()
    if p.lower().startswith("onedrive:"):
        return "nuvem", p[len("onedrive:"):].replace("\\", "/").strip("/")
    m = re.search(r"onedrive - [^\\/]+[\\/](.+)$", p, re.I)
    if m:
        return "nuvem", m.group(1).replace("\\", "/").strip("/")
    if re.search(r"onedrive - [^\\/]+[\\/]?$", p, re.I):
        return "nuvem", ""
    return "local", p


def _volume(n):
    v = float(n or 0)
    for unidade in ("bytes", "KB", "MB", "GB", "TB"):
        if v < 1024 or unidade == "TB":
            break
        v /= 1024
    return f"{int(v)} bytes" if unidade == "bytes" else f"{v:.1f} {unidade}"


def _info(progresso, **dados):
    """Repassa o andamento ao painel (fase, contagens, início da fase)."""
    if progresso:
        progresso(dados)


def _spec(pasta, rel):
    tipo, caminho = classificar(pasta)
    if tipo == "nuvem":
        return "onedrive:/" + (caminho + "/" + rel).strip("/")
    return str(Path(caminho) / Path(rel.replace("/", os.sep)))


def varrer_local(pasta, cancelado=None, progresso=None, paralelo=8):
    """Varre listando várias pastas em paralelo e usando os dados que a
    própria listagem traz (sem um 'stat' por arquivo) — em pasta de rede
    isso é uma ordem de grandeza mais rápido que o passeio simples."""
    import queue

    base = caminhos.longo(pasta)
    if not os.path.isdir(base):
        raise ValueError(f"Pasta local não encontrada: {pasta}")
    arquivos = {}
    trava = threading.Lock()
    fila = queue.Queue()
    fila.put(base)
    pendencias = {"n": 1}
    parar = threading.Event()

    def trabalhador():
        while True:
            pasta_atual = fila.get()
            if pasta_atual is None:
                return
            try:
                if not parar.is_set():
                    try:
                        with os.scandir(pasta_atual) as listagem:
                            for entrada in listagem:
                                try:
                                    if entrada.is_dir(follow_symlinks=False):
                                        with trava:
                                            pendencias["n"] += 1
                                        fila.put(entrada.path)
                                    else:
                                        st = entrada.stat(follow_symlinks=False)
                                        rel = os.path.relpath(
                                            entrada.path, base).replace(os.sep, "/")
                                        with trava:
                                            arquivos[rel] = {
                                                "tamanho": st.st_size, "hash": None,
                                                "mtime": int(st.st_mtime)}
                                except OSError:
                                    continue
                    except OSError:
                        pass
            finally:
                with trava:
                    pendencias["n"] -= 1
                    acabou = pendencias["n"] == 0
                if acabou:
                    for _ in range(max(1, paralelo)):
                        fila.put(None)

    threads = [threading.Thread(target=trabalhador, daemon=True)
               for _ in range(max(1, paralelo))]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads):
            for t in threads:
                t.join(0.2)
            if cancelado:
                cancelado()
            _info(progresso, fase="varrendo a pasta local", arquivos=len(arquivos))
    except BaseException:
        parar.set()
        raise
    return arquivos


def varrer_qualquer(graph, pasta, vazio_se_faltar=False, cancelado=None, progresso=None):
    tipo, caminho = classificar(pasta)
    try:
        if tipo == "nuvem":
            return graph.varrer(caminho, cancelado=cancelado, progresso=progresso), tipo
        return varrer_local(caminho, cancelado=cancelado, progresso=progresso), tipo
    except Exception as e:
        if vazio_se_faltar and "não encontrada" in str(e):
            return {}, tipo
        raise


def _hash_de(graph, pasta, rel, info):
    if info.get("hash"):
        return info["hash"]
    tipo, caminho = classificar(pasta)
    if tipo == "local":
        return quickxor.hash_arquivo(Path(caminho) / Path(rel.replace("/", os.sep)))
    return None


# ---------- situação 1: envio da pasta local ao OneDrive ----------

def _nome_nuvem(rel):
    """Nome como o OneDrive o guarda — a mesma limpeza que o envio aplica ao
    subir: pontas sem espaço/ponto, invisíveis (controle/formatação) fora,
    espaço rígido vira espaço comum."""
    partes = []
    for seg in (rel or "").split("/"):
        s = seg.replace("\u00a0", " ")
        s = "".join(c for c in s
                    if unicodedata.category(c) not in ("Cc", "Cf", "Co"))
        s = s.strip().rstrip(". ").strip()
        partes.append(s or "_")
    return "/".join(partes)


def analisar_envio(graph, pasta_local, pasta_onedrive, conferir_conteudo=True,
                   cancelado=None, progresso=None):
    locais = varrer_local(pasta_local, cancelado=cancelado, progresso=progresso)
    print(f"[análise] pasta local varrida: {len(locais)} arquivos", flush=True)
    _tipo, destino = classificar(pasta_onedrive)
    if _tipo == "local":
        destino = pasta_onedrive.replace("\\", "/").strip("/")
    nuvem, _ = varrer_qualquer(graph, "onedrive:/" + destino, vazio_se_faltar=True,
                               cancelado=cancelado, progresso=progresso)
    # a nuvem guarda os nomes já limpos: compara pelos nomes limpos
    nuvem = {_nome_nuvem(r): i for r, i in nuvem.items()}

    pares = sum(1 for r, i in locais.items()
                if _nome_nuvem(r) in nuvem
                and nuvem[_nome_nuvem(r)]["tamanho"] == i["tamanho"]) if conferir_conteudo else 0
    inicio_fase = time.time()
    itens, ja_enviados, conferidos = [], 0, 0
    for rel, info in sorted(locais.items()):
        if cancelado:
            cancelado()
        origem = str(Path(pasta_local) / Path(rel.replace("/", os.sep)))
        alvo = "onedrive:/" + (destino + "/" + rel).strip("/")
        chave = _nome_nuvem(rel)
        if chave not in nuvem:
            itens.append({"acao": "enviar", "origem": origem, "destino": alvo,
                          "tamanho": info["tamanho"]})
            continue
        n = nuvem[chave]
        if n["tamanho"] != info["tamanho"]:
            itens.append({"acao": "atencao", "origem": origem, "destino": alvo,
                          "tamanho": info["tamanho"],
                          "detalhe": f"tamanhos diferem — local {info['tamanho']}, nuvem {n['tamanho']}"})
        elif conferir_conteudo and n.get("hash"):
            conferidos += 1
            if conferidos % 10 == 0:
                _info(progresso, fase="conferindo conteúdo (hash)", feitos=conferidos,
                      total=pares, inicio_fase=inicio_fase)
            if quickxor.hash_arquivo(origem) != n["hash"]:
                itens.append({"acao": "atencao", "origem": origem, "destino": alvo,
                              "tamanho": info["tamanho"],
                              "detalhe": "mesmo tamanho, conteúdo diferente (hash divergente)"})
            else:
                ja_enviados += 1
        else:
            ja_enviados += 1

    locais_limpos = {_nome_nuvem(r) for r in locais}
    somente_nuvem = sorted(r for r in nuvem if r not in locais_limpos)
    resumo = {
        "pasta_local": pasta_local, "pasta_onedrive": "/" + destino,
        "arquivos_na_pasta_local": len(locais), "arquivos_no_onedrive": len(nuvem),
        "ja_enviados_e_conferidos": ja_enviados,
        "a_enviar": sum(1 for i in itens if i["acao"] == "enviar"),
        "atencao": sum(1 for i in itens if i["acao"] == "atencao"),
        "somente_na_nuvem": len(somente_nuvem),
        "exemplos_somente_na_nuvem": somente_nuvem[:20],
        "volume_a_enviar": _volume(sum(i["tamanho"] or 0 for i in itens
                                       if i["acao"] == "enviar")),
    }
    return resumo, itens


def analisar_envio_varias(graph, pastas_locais, base_onedrive, conferir_conteudo=True,
                          cancelado=None, progresso=None):
    """Várias pastas locais de uma vez: cada uma vira uma subpasta da base
    no OneDrive, com o nome da própria pasta."""
    _t, base = classificar(base_onedrive)
    if _t == "local":
        base = base_onedrive.replace("\\", "/").strip("/")
    todos = []
    por_pasta = []
    totais = {"a_enviar": 0, "ja_enviados_e_conferidos": 0, "atencao": 0,
              "arquivos_nas_pastas_locais": 0, "somente_na_nuvem": 0}
    pastas = [p.strip().strip('"') for p in pastas_locais if p.strip().strip('"')]
    for pasta in pastas:
        nome = os.path.basename(pasta.rstrip("\\/"))
        destino = "onedrive:/" + (base + "/" + nome).strip("/")
        _info(progresso, fase=f"analisando a pasta {nome}")
        r, its = analisar_envio(graph, pasta, destino, conferir_conteudo,
                                cancelado=cancelado, progresso=progresso)
        todos += its
        totais["a_enviar"] += r["a_enviar"]
        totais["ja_enviados_e_conferidos"] += r["ja_enviados_e_conferidos"]
        totais["atencao"] += r["atencao"]
        totais["arquivos_nas_pastas_locais"] += r["arquivos_na_pasta_local"]
        totais["somente_na_nuvem"] += r["somente_na_nuvem"]
        por_pasta.append(f"{nome}: {r['a_enviar']} a enviar, "
                         f"{r['ja_enviados_e_conferidos']} já na nuvem")
    resumo = {"pastas_locais": len(pastas), "base_no_onedrive": "/" + base}
    resumo.update(totais)
    resumo["volume_a_enviar"] = _volume(sum(i["tamanho"] or 0 for i in todos
                                            if i["acao"] == "enviar"))
    resumo["por_pasta"] = " · ".join(por_pasta)
    return resumo, todos


def executar_envio_item(graph, item):
    hash_local = quickxor.hash_arquivo(item["origem"])
    _tipo, destino = classificar(item["destino"])
    # a resposta do próprio envio já traz os metadados — evita uma segunda consulta
    meta = graph.enviar(item["origem"], destino) or {}
    if meta.get("size") is None:
        meta = graph.metadados(destino) or {}
        if not meta:
            raise RuntimeError("enviado, mas não encontrado na conferência")
    if meta.get("size") != os.path.getsize(caminhos.longo(item["origem"])):
        raise RuntimeError(f"enviado, mas o tamanho na nuvem ({meta.get('size')}) difere do local")
    hash_nuvem = ((meta.get("file") or {}).get("hashes") or {}).get("quickXorHash")
    if hash_nuvem and hash_nuvem != hash_local:
        raise RuntimeError("enviado, mas o hash na nuvem difere do local")
    return "enviado e conferido" + (" (hash)" if hash_nuvem else " (tamanho)")


# ---------- situação 2: comparação entre duas pastas ----------

def analisar_comparacao(graph, pasta_a, pasta_b, direcao="ambas", conferir_conteudo=True,
                        cancelado=None, progresso=None):
    # quando a cópia é só numa direção, a pasta de destino pode ainda não
    # existir: ela é criada na execução (a pasta de ORIGEM precisa existir)
    _info(progresso, fase="varrendo a pasta A")
    va, _ = varrer_qualquer(graph, pasta_a, vazio_se_faltar=(direcao == "b_para_a"),
                            cancelado=cancelado, progresso=progresso)
    print(f"[análise] pasta A varrida: {len(va)} arquivos", flush=True)
    _info(progresso, fase="varrendo a pasta B")
    vb, _ = varrer_qualquer(graph, pasta_b, vazio_se_faltar=(direcao == "a_para_b"),
                            cancelado=cancelado, progresso=progresso)
    print(f"[análise] pasta B varrida: {len(vb)} arquivos — comparando...", flush=True)
    pares = sum(1 for r, i in va.items()
                if r in vb and vb[r]["tamanho"] == i["tamanho"]) if conferir_conteudo else 0
    inicio_fase = time.time()
    itens = []
    iguais = 0
    conferidos = 0
    for rel in sorted(set(va) | set(vb)):
        if cancelado:
            cancelado()
        em_a, em_b = rel in va, rel in vb
        if em_a and not em_b:
            if direcao in ("ambas", "a_para_b"):
                itens.append({"acao": "copiar", "origem": _spec(pasta_a, rel),
                              "destino": _spec(pasta_b, rel), "tamanho": va[rel]["tamanho"],
                              "detalhe": "só existe na pasta A"})
            else:
                itens.append({"acao": "informativo", "origem": _spec(pasta_a, rel),
                              "tamanho": va[rel]["tamanho"], "detalhe": "só existe na pasta A"})
        elif em_b and not em_a:
            if direcao in ("ambas", "b_para_a"):
                itens.append({"acao": "copiar", "origem": _spec(pasta_b, rel),
                              "destino": _spec(pasta_a, rel), "tamanho": vb[rel]["tamanho"],
                              "detalhe": "só existe na pasta B"})
            else:
                itens.append({"acao": "informativo", "origem": _spec(pasta_b, rel),
                              "tamanho": vb[rel]["tamanho"], "detalhe": "só existe na pasta B"})
        else:
            ta, tb = va[rel]["tamanho"], vb[rel]["tamanho"]
            if ta != tb:
                itens.append({"acao": "atencao", "origem": _spec(pasta_a, rel),
                              "destino": _spec(pasta_b, rel), "tamanho": ta,
                              "detalhe": f"existe nas duas, tamanhos diferem (A {ta} × B {tb})"})
                continue
            if conferir_conteudo:
                ha = _hash_de(graph, pasta_a, rel, va[rel])
                hb = _hash_de(graph, pasta_b, rel, vb[rel])
                conferidos += 1
                if conferidos % 10 == 0:
                    _info(progresso, fase="conferindo conteúdo (hash)", feitos=conferidos,
                          total=pares, inicio_fase=inicio_fase)
                if conferidos % 100 == 0:
                    print(f"[análise] conteúdo conferido em {conferidos} arquivos...", flush=True)
                if ha and hb and ha != hb:
                    itens.append({"acao": "atencao", "origem": _spec(pasta_a, rel),
                                  "destino": _spec(pasta_b, rel), "tamanho": ta,
                                  "detalhe": "existe nas duas, mesmo tamanho, conteúdo diferente"})
                    continue
            iguais += 1
    resumo = {
        "pasta_a": pasta_a, "pasta_b": pasta_b, "direcao": direcao,
        "arquivos_em_a": len(va), "arquivos_em_b": len(vb), "iguais_nas_duas": iguais,
        "faltando_copiar": sum(1 for i in itens if i["acao"] == "copiar"),
        "atencao": sum(1 for i in itens if i["acao"] == "atencao"),
        "volume_a_copiar": _volume(sum(i["tamanho"] or 0 for i in itens
                                       if i["acao"] == "copiar")),
    }
    if direcao == "b_para_a" and not va:
        resumo["observacao"] = "a pasta A ainda não existe — será criada na execução"
    elif direcao == "a_para_b" and not vb:
        resumo["observacao"] = "a pasta B ainda não existe — será criada na execução"
    return resumo, itens


def analisar_corrigido_por_empresa(graph, pasta_fonte, pasta_referencia,
                                   pasta_corrigido, conferir_conteudo=True,
                                   cancelado=None, progresso=None, emitir=None,
                                   levar_pastas_novas=False, conferir_empresa=None):
    """A pasta-mãe contém uma subpasta por EMPRESA: roda o Corrigido empresa
    por empresa (Corrigido\\EMPRESA\\...). Empresa só em A entra inteira
    (nova); empresa só em B entra pela base. Dentro de cada empresa, pastas
    que só A possui ficam de fora, salvo levar_pastas_novas=True."""
    def _tops(pasta):
        tipo, caminho = classificar(pasta)
        if tipo != "local":
            raise ValueError("o modo por empresa exige pastas locais")
        try:
            with os.scandir(caminhos.longo(caminho)) as listagem:
                return {e.name for e in listagem if e.is_dir(follow_symlinks=False)}
        except OSError:
            return set()

    empresas = sorted(_tops(pasta_fonte) | _tops(pasta_referencia),
                      key=str.casefold)
    totais = {}
    todos = []
    bytes_total = 0
    novas_exemplos = []
    fora_exemplos = []
    sem_conferencia = []
    for n, nome in enumerate(empresas, start=1):
        if cancelado:
            cancelado()

        def progresso_emp(dados, _n=n, _nome=nome):
            dados = dict(dados)
            dados["fase"] = (f"empresa {_n} de {len(empresas)} ({_nome}) — "
                             + str(dados.get("fase", "")))
            _info(progresso, **dados)

        r, itens = analisar_corrigido(
            graph, _subpasta(pasta_fonte, nome), _subpasta(pasta_referencia, nome),
            _subpasta(pasta_corrigido, nome), conferir_conteudo,
            cancelado=cancelado, progresso=progresso_emp, tolerar_faltas=True,
            levar_pastas_novas=levar_pastas_novas, conferir_empresa=conferir_empresa)
        for chave, valor in r.items():
            if isinstance(valor, int):
                totais[chave] = totais.get(chave, 0) + valor
        bytes_total += sum(i["tamanho"] or 0 for i in itens if i["acao"] == "copiar")
        if r.get("pastas_novas_de_a_levadas"):
            novas_exemplos.append(nome)
        if r.get("pastas_de_a_fora_do_b"):
            fora_exemplos.append(nome)
        if r.get("conferencia_de_empresa"):
            sem_conferencia.append(nome)
        if emitir:
            emitir(itens)
        else:
            todos += itens
    resumo = {"empresas_processadas": len(empresas),
              "pasta_fonte_a": pasta_fonte,
              "pasta_referencia_b": pasta_referencia,
              "pasta_corrigido": pasta_corrigido}
    resumo.update(totais)
    resumo["volume_a_copiar"] = _volume(bytes_total)
    if novas_exemplos:
        resumo["empresas_com_pastas_novas_de_a"] = \
            " · ".join(novas_exemplos[:25])
    if fora_exemplos:
        resumo["empresas_com_pastas_fora_do_b"] = \
            " · ".join(fora_exemplos[:25])
    if sem_conferencia:
        resumo["empresas_fora_da_lista_sem_conferencia"] = \
            " · ".join(sem_conferencia[:25])
    return resumo, todos


def analisar_corrigido(graph, pasta_fonte, pasta_referencia, pasta_corrigido,
                       conferir_conteudo=True, cancelado=None, progresso=None,
                       tolerar_faltas=False, levar_pastas_novas=False,
                       conferir_empresa=None):
    """Corrigido = cópia COMPLETA de B (referência) + arquivos de A (fonte)
    que faltam em B, SOMENTE dentro das pastas de 1º nível que B possui.
    Pastas que só A tem ficam de fora (contadas no resumo), salvo
    levar_pastas_novas=True — exceção: B vazio/inexistente (empresa nova no
    modo por empresa) leva A inteira. Mesmo nome com conteúdo diferente entra
    como ' (2)' (os dois ficam salvos); a estrutura de 1º nível de B é
    espelhada mesmo vazia. Fonte e referência intocadas."""
    _info(progresso, fase="varrendo a referência (B)")
    va, _ = varrer_qualquer(graph, pasta_referencia, vazio_se_faltar=tolerar_faltas,
                            cancelado=cancelado, progresso=progresso)
    _info(progresso, fase="varrendo a fonte (A)")
    vb, _ = varrer_qualquer(graph, pasta_fonte, vazio_se_faltar=tolerar_faltas,
                            cancelado=cancelado, progresso=progresso)
    _info(progresso, fase="varrendo a pasta Corrigido")
    vc, _ = varrer_qualquer(graph, pasta_corrigido, vazio_se_faltar=True,
                            cancelado=cancelado, progresso=progresso)

    # a régua da referência é o PRIMEIRO nível (as categorias: DIRF, Guias,
    # PGDAS...): existindo a categoria em B, os níveis internos (ano/mês)
    # são criados livremente no Corrigido
    tipo_b, caminho_b = classificar(pasta_referencia)
    topos_b_nomes = []
    if tipo_b == "local":
        try:
            with os.scandir(caminhos.longo(caminho_b)) as listagem:
                topos_b_nomes = [e.name for e in listagem
                                 if e.is_dir(follow_symlinks=False)]
        except OSError:
            pass
    if not topos_b_nomes:
        topos_b_nomes = sorted({rel.split("/", 1)[0] for rel in va if "/" in rel})
    topos_b = {n.casefold() for n in topos_b_nomes}
    # B sem nada (nem arquivo, nem pasta) = empresa nova no modo por empresa:
    # A entra inteira, senão a empresa sumiria do Corrigido
    b_vazio = not va and not topos_b
    va_cf = {rel.casefold(): info for rel, info in va.items()}

    # conferência "o documento é desta empresa?" (CNPJ/razão no conteúdo),
    # aplicada aos acrescentados de A; a empresa é a pasta da fonte
    confere = None
    empresa_fora_da_lista = False
    if conferir_empresa:
        tipo_f, caminho_f = classificar(pasta_fonte)
        if tipo_f == "local":
            nome_emp = os.path.basename(os.path.normpath(caminho_f))
            entradas = conferir_empresa.get("entradas") or []
            raizes_alvo, nomes_alvo, achou = _alvo_da_empresa(nome_emp, entradas)
            if achou:
                confere = {
                    "raizes_alvo": raizes_alvo, "nomes_alvo": nomes_alvo,
                    "raizes_lista": set().union(*(e["raizes"] for e in entradas))
                                    if entradas else set(),
                    "cache": conferir_empresa.get("cache")}
            else:
                empresa_fora_da_lista = True
    vc_cf = {rel.casefold(): info for rel, info in vc.items()}

    itens = []
    iguais = ja_no_corrigido = divergentes = 0
    da_referencia = 0
    pastas_novas = set()
    pastas_fora = set()
    arquivos_fora = 0
    fora_empresa = sem_identificacao = 0
    vereditos_novos = []
    ocupadas = set()
    inicio = time.time()

    # 1ª camada: TUDO que há na referência (B) vai para o Corrigido
    for n, (rel, info) in enumerate(sorted(va.items())):
        if cancelado:
            cancelado()
        if n % 2000 == 0:
            _info(progresso, fase="copiando a base da referência (B)", feitos=n,
                  total=len(va), inicio_fase=inicio)
        ja = vc_cf.get(rel.casefold())
        if ja and ja["tamanho"] == info["tamanho"]:
            ja_no_corrigido += 1
            ocupadas.add(rel.casefold())
            continue
        ocupadas.add(rel.casefold())
        itens.append({"acao": "copiar", "origem": _spec(pasta_referencia, rel),
                      "destino": _spec(pasta_corrigido, rel),
                      "tamanho": info["tamanho"],
                      "detalhe": "base da referência (B)"})
        da_referencia += 1

    # 2ª camada: o que existe em A e falta em B
    for n, (rel, info) in enumerate(sorted(vb.items())):
        if cancelado:
            cancelado()
        # com hash/conferência ligados cada item exige ler arquivos inteiros:
        # o painel mostra o arquivo da vez para "lento" não parecer "travado"
        if n % (50 if confere else 200) == 0:
            _info(progresso, fase="completando com os faltantes de A", feitos=n,
                  total=len(vb), inicio_fase=inicio, arquivo=rel)
        topo = rel.split("/", 1)[0] if "/" in rel else None
        pasta_nova = bool(topo and topo.casefold() not in topos_b)
        if pasta_nova:
            if not (levar_pastas_novas or b_vazio):
                # a régua é o B: pasta que só A possui fica de fora
                pastas_fora.add(topo)
                arquivos_fora += 1
                continue
            pastas_novas.add(topo)
        existente = va_cf.get(rel.casefold())
        sufixo_nota = ""
        rel_destino = rel
        divergente = existente is not None
        if divergente:
            mesmo_tamanho = existente["tamanho"] == info["tamanho"]
            mesmo_conteudo = mesmo_tamanho
            if mesmo_tamanho and conferir_conteudo:
                mesmo_conteudo = _conteudo_igual(_spec(pasta_referencia, rel),
                                                 _spec(pasta_fonte, rel))
            if mesmo_conteudo:
                iguais += 1
                continue
        if confere is not None:
            veredito = _veredito_cacheado(_spec(pasta_fonte, rel), info,
                                          confere, vereditos_novos)
            if veredito.startswith("outra:"):
                fora_empresa += 1
                itens.append({"acao": "informativo",
                              "origem": _spec(pasta_fonte, rel), "destino": None,
                              "tamanho": info["tamanho"],
                              "detalhe": "não copiado — o documento cita outra "
                                         f"empresa da lista (CNPJ raiz {veredito[6:]})"})
                continue
            if veredito == "sem":
                sem_identificacao += 1
        if divergente:
            rel_destino = _com_sufixo(rel, 2)
            divergentes += 1
            sufixo_nota = (" — existe na referência (B) com conteúdo diferente: os dois ficam salvos"
                           f' (este como "{posixpath.basename(rel_destino)}")')
        # vaga no Corrigido (reexecução conta o que já está lá)
        vez = 2 if rel_destino != rel else 1
        while True:
            ja = vc_cf.get(rel_destino.casefold())
            if ja and ja["tamanho"] == info["tamanho"]:
                rel_destino = None  # já está no Corrigido
                break
            if (ja is None and rel_destino.casefold() not in ocupadas):
                break
            vez += 1
            rel_destino = _com_sufixo(rel, vez)
        if rel_destino is None:
            ja_no_corrigido += 1
            continue
        ocupadas.add(rel_destino.casefold())
        base_detalhe = (f'pasta nova de A ("{topo}")' if pasta_nova
                        else "faltava na referência (B)")
        itens.append({"acao": "copiar", "origem": _spec(pasta_fonte, rel),
                      "destino": _spec(pasta_corrigido, rel_destino),
                      "tamanho": info["tamanho"],
                      "detalhe": base_detalhe + sufixo_nota})

    # o Corrigido espelha TODAS as pastas de 1º nível de B, mesmo as que não
    # receberam arquivo nenhum
    tipo_c, caminho_c = classificar(pasta_corrigido)
    tops_corrigido = {rel.split("/", 1)[0].casefold() for rel in vc if "/" in rel}
    if tipo_c == "local":
        try:
            with os.scandir(caminhos.longo(caminho_c)) as listagem:
                tops_corrigido |= {e.name.casefold() for e in listagem
                                   if e.is_dir(follow_symlinks=False)}
        except OSError:
            pass
    pastas_a_criar = 0
    for nome_topo in sorted(topos_b_nomes):
        if nome_topo.casefold() not in tops_corrigido:
            itens.append({"acao": "criar_pasta",
                          "destino": _spec(pasta_corrigido, nome_topo),
                          "tamanho": None,
                          "detalhe": "pasta da estrutura da referência (B)"})
            pastas_a_criar += 1

    resumo = {
        "pastas_da_estrutura_a_criar": pastas_a_criar,
        "pasta_fonte_a": pasta_fonte, "pasta_referencia_b": pasta_referencia,
        "pasta_corrigido": pasta_corrigido,
        "arquivos_na_fonte_a": len(vb), "arquivos_na_referencia_b": len(va),
        "iguais_ja_na_referencia": iguais,
        "base_da_referencia_a_copiar": da_referencia,
        "faltantes_de_a_a_copiar": sum(1 for i in itens if i["acao"] == "copiar")
                                   - da_referencia,
        "a_copiar": sum(1 for i in itens if i["acao"] == "copiar"),
        "ja_no_corrigido": ja_no_corrigido,
        "salvos_em_dobro_por_divergencia": divergentes,
        "pastas_novas_de_a_levadas": len(pastas_novas),
        "volume_a_copiar": _volume(sum(i["tamanho"] or 0 for i in itens
                                       if i["acao"] == "copiar")),
    }
    if pastas_novas:
        resumo["exemplos_de_pastas_novas_de_a"] = " · ".join(sorted(pastas_novas)[:25])
    if pastas_fora:
        resumo["pastas_de_a_fora_do_b"] = len(pastas_fora)
        resumo["arquivos_de_a_fora_do_b"] = arquivos_fora
        resumo["exemplos_de_pastas_de_a_fora_do_b"] = \
            " · ".join(sorted(pastas_fora)[:25])
    if conferir_empresa:
        if confere is not None:
            resumo["fora_por_ser_de_outra_empresa"] = fora_empresa
            resumo["sem_identificacao_copiados_pela_pasta"] = sem_identificacao
            cache = confere.get("cache")
            if cache and vereditos_novos:
                cache.salvar_lote(vereditos_novos)
        elif empresa_fora_da_lista:
            resumo["conferencia_de_empresa"] = \
                "pasta fora da lista de empresas — sem conferência de conteúdo"
    return resumo, itens


_pastas_ja_criadas = set()


def criar_pasta_destino(graph, destino):
    tipo, caminho = classificar(destino)
    if tipo == "local":
        os.makedirs(caminhos.longo(caminho), exist_ok=True)
    else:
        graph.garantir_pasta(caminho)
    return "pasta criada"


def copiar_item(graph, origem, destino):
    """Copia sem nunca sobrescrever, em qualquer combinação local/nuvem."""
    to, co = classificar(origem)
    td, cd = classificar(destino)
    if to == "local" and td == "local":
        cd_fs = caminhos.longo(cd)
        if os.path.exists(cd_fs):
            raise RuntimeError(f"já existe no destino (nada foi sobrescrito): {cd}")
        # piscada da unidade de rede (WinError 3/53/59/64...): espera e re-tenta
        for tentativa in (1, 2, 3):
            try:
                pasta = os.path.dirname(cd_fs)
                if pasta and pasta not in _pastas_ja_criadas:
                    os.makedirs(pasta, exist_ok=True)
                    _pastas_ja_criadas.add(pasta)
                shutil.copy2(caminhos.longo(co), cd_fs)
                break
            except OSError:
                _pastas_ja_criadas.discard(os.path.dirname(cd_fs))
                if tentativa == 3:
                    raise
                time.sleep(5 * tentativa)
    elif to == "local" and td == "nuvem":
        graph.enviar(co, cd)
    elif to == "nuvem" and td == "local":
        graph.baixar(co, cd)
    else:
        if posixpath.basename(co) != posixpath.basename(cd):
            raise RuntimeError("cópia na nuvem mantém o nome do arquivo")
        graph.copiar_nuvem(co, posixpath.dirname(cd))
    return "copiado"


# ---------- situação 3: notas dos últimos N anos, por ano/mês ----------

def _normalizar(texto):
    t = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def ano_mes_do_texto(texto):
    """-> (ano|None, mes|None) extraídos de um nome de pasta/arquivo."""
    t = _normalizar(texto)
    m = re.search(r"(?<!\d)(20\d{2})[-_. /\\]*(0[1-9]|1[0-2])(?!\d)", t)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(?<!\d)(0[1-9]|1[0-2])[-_. /\\]*(20\d{2})(?!\d)", t)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.search(r"\b" + _RE_NOME_MES + r"[\s._/-]*(?:de[\s._-]+)?(20\d{2})(?!\d)", t)
    if m:
        return int(m.group(2)), _MESES[m.group(1)[:3]]
    m = re.search(r"(?<!\d)(20\d{2})[\s._/-]*" + _RE_NOME_MES + r"\b", t)
    if m:
        return int(m.group(1)), _MESES[m.group(2)[:3]]
    ano = mes = None
    # nome de mês sozinho só vale quando a pasta é ESSENCIALMENTE o mês
    # ("Maio", "05 - Maio") — "Sabor do Mar" não é março
    m = re.fullmatch(r"\s*(?:\d{1,2}[\s._-]*)?" + _RE_NOME_MES + r"\s*", t)
    if m:
        mes = _MESES[m.group(1)[:3]]
    m = re.fullmatch(r"\s*(0?[1-9]|1[0-2])\s*", t)
    if m and mes is None:
        mes = int(m.group(1))
    m = re.search(r"(?<!\d)(20\d{2})(?!\d)", t)
    if m:
        ano = int(m.group(1))
    return ano, mes


def data_da_nota(caminho):
    """Lê a data de emissão dentro da própria nota: XML (NF-e, campo dhEmi/dEmi)
    ou PDF com texto (procura a data junto de 'emissão'). -> (ano, mes) ou None."""
    nome = str(caminho).lower()
    caminho = caminhos.longo(caminho)
    try:
        if nome.endswith(".xml"):
            import xml.etree.ElementTree as ET
            raiz = ET.parse(caminho).getroot()
            for el in raiz.iter():
                tag = el.tag.rsplit("}", 1)[-1].lower()
                if tag in ("dhemi", "demi", "dtemissao", "dataemissao") and el.text:
                    m = re.search(r"(20\d{2})-(0[1-9]|1[0-2])", el.text)
                    if m:
                        return int(m.group(1)), int(m.group(2))
            return None
        if nome.endswith(".pdf"):
            from pypdf import PdfReader
            # a emissão quase sempre está na 1ª página: só lê a 2ª se precisar
            paginas = PdfReader(caminho).pages
            for pagina in paginas[:2]:
                t = _normalizar(pagina.extract_text() or "")
                m = re.search(r"emiss[a-z]*\W{0,60}?([0-3]\d)[/. -]([01]\d)[/. -](20\d{2})", t, re.S)
                if m and 1 <= int(m.group(2)) <= 12:
                    return int(m.group(3)), int(m.group(2))
                m = re.search(r"(20\d{2})-(0[1-9]|1[0-2])-[0-3]\d", t)
                if m:
                    return int(m.group(1)), int(m.group(2))
                m = re.search(r"\b([0-3]\d)/([01]\d)/(20\d{2})\b", t)
                if m and 1 <= int(m.group(2)) <= 12:
                    return int(m.group(3)), int(m.group(2))
    except Exception:
        return None
    return None


def _com_sufixo(rel, n):
    base, ext = posixpath.splitext(rel)
    return f"{base} ({n}){ext}"


def _conteudo_igual(a, b):
    ta, ca = classificar(a)
    tb, cb = classificar(b)
    if ta != "local" or tb != "local":
        return False
    try:
        return quickxor.hash_arquivo(ca) == quickxor.hash_arquivo(cb)
    except OSError:
        return False


def periodo_do_caminho(componentes):
    """Combina as pastas do caminho, da mais interna para a mais externa
    (ex.: ['2023', '05 - Maio'] -> (2023, 5))."""
    ano = mes = None
    for comp in reversed(componentes):
        a, m = ano_mes_do_texto(comp)
        if m and mes is None:
            mes = m
        if a and ano is None:
            ano = a
        if ano and mes:
            return ano, mes
    return None


def _ler_emissoes(origem, arquivos, cache, paralelo, cancelado, progresso):
    """Lê a emissão dentro das notas em paralelo, usando e alimentando o cache.
    -> {rel: (ano, mes) | "sem"} — "sem" = já lida, sem data legível."""
    periodos = {}
    pendentes = []
    inicio_conferencia = time.time()
    for posicao, (rel, info) in enumerate(arquivos.items()):
        if posicao % 50000 == 0:
            if cancelado:
                cancelado()
            _info(progresso, fase="conferindo a memória de leituras",
                  feitos=posicao, total=len(arquivos), inicio_fase=inicio_conferencia)
        spec = _spec(origem, rel)
        guardado = cache.obter(spec, info["tamanho"], info.get("mtime")) if cache else None
        if guardado is not None:
            periodos[rel] = guardado
        else:
            pendentes.append((rel, spec, info))
    if not pendentes:
        return periodos
    inicio = time.time()
    feitos = 0
    ja_em_memoria = len(periodos)
    novos = []

    # ler PDF consome processador, não rede: para lotes grandes, processos
    # (vários núcleos de verdade); para poucos arquivos, threads bastam
    usar_processos = len(pendentes) > 400
    trabalhadores = max(1, min(paralelo, (os.cpu_count() or 4) if usar_processos else paralelo))
    executor_cls = ProcessPoolExecutor if usar_processos else ThreadPoolExecutor
    opcoes_map = {"chunksize": 32} if usar_processos else {}
    rotulo = (f"lendo a emissão dentro das notas ({trabalhadores} núcleos"
              if usar_processos else
              f"lendo a emissão dentro das notas ({trabalhadores} em paralelo")
    rotulo += f", {ja_em_memoria} vindas da memória)"

    with executor_cls(max_workers=trabalhadores) as executor:
        resultados = executor.map(data_da_nota, [spec for _, spec, _ in pendentes], **opcoes_map)
        for (rel, spec, info), p in zip(pendentes, resultados):
            if cancelado:
                cancelado()
            periodos[rel] = p or "sem"
            novos.append((spec, info["tamanho"], info.get("mtime") or 0,
                          p[0] if p else 0, p[1] if p else 0))
            feitos += 1
            if feitos % 200 == 0:
                _info(progresso, fase=rotulo, feitos=feitos,
                      total=len(pendentes), inicio_fase=inicio)
            if cache and len(novos) >= 2000:
                cache.salvar_lote(novos)
                novos = []
    if cache and novos:
        cache.salvar_lote(novos)
    return periodos


PALAVRAS_APOIO = ["relatorio", "resumo", "listagem", "totais", "movimento",
                  "conferencia", "reducao"]


_TOKENS_GENERICOS = {"ltda", "me", "epp", "eireli", "sa", "ss", "cia", "filial",
                     "sociedade", "simples", "de", "do", "da", "dos", "das", "e"}


def _nome_chave(texto):
    """Nome normalizado para casamento: sem acento, sem pontuação, sem
    LTDA/ME/EPP/números de filial."""
    t = re.sub(r"[^a-z0-9]+", " ", _normalizar(texto))
    tokens = [tk for tk in t.split()
              if not tk.isdigit() and tk not in _TOKENS_GENERICOS]
    return " ".join(tokens)


def _nome_bate(nome_pasta, nomes_lista):
    fn = _nome_chave(nome_pasta)
    if len(fn) < 4:
        return False
    fc = fn.replace(" ", "")
    for r in nomes_lista:
        if (fn == r or r.startswith(fn + " ") or fn.startswith(r + " ")
                or (len(fn) >= 6 and r.startswith(fn))
                or (len(r) >= 6 and fn.startswith(r))):
            return True
        # forma compacta: "A.P. Oxigenio" ("a p oxigenio") casa com "Ap Oxigenio"
        rc = r.replace(" ", "")
        if len(fc) >= 6 and (rc.startswith(fc) or fc.startswith(rc)):
            return True
    return False


def carregar_lista_empresas(caminho):
    """Lê a lista de empresas: CNPJ/CPF por linha + razão social; linha só
    com texto vira apelido. -> {"documentos": set, "nomes": set normalizado}."""
    docs = set()
    nomes = set()
    with open(caminhos.longo(caminho), encoding="utf-8", errors="ignore") as f:
        for linha in f:
            linha = linha.split("#", 1)[0].strip()
            if not linha:
                continue
            for trecho in re.findall(r"[\d./-]{11,}", linha):
                d = re.sub(r"\D", "", trecho)
                if len(d) in (11, 14):
                    docs.add(d)
            texto = re.sub(r"[\d./-]{11,}", " ", linha)
            chave = _nome_chave(texto)
            if chave:
                nomes.add(chave)
    return {"documentos": docs, "nomes": nomes}


def _cnpj_valido(d):
    """Dígitos verificadores do CNPJ conferem? Mata coincidências numéricas."""
    if len(d) != 14 or len(set(d)) == 1:
        return False
    pesos = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    s = sum(int(x) * p for x, p in zip(d[:12], pesos))
    dv1 = 11 - s % 11
    dv1 = 0 if dv1 > 9 else dv1
    s = sum(int(x) * p for x, p in zip(d[:13], [6] + pesos))
    dv2 = 11 - s % 11
    dv2 = 0 if dv2 > 9 else dv2
    return d[12] == str(dv1) and d[13] == str(dv2)


def _bate_documentos(rel, raizes8, docs11):
    """O caminho contém algum CNPJ da lista (pela RAIZ, com dígitos
    verificadores válidos — matriz e filiais casam juntas) ou um CPF?"""
    for corrida in re.findall(r"\d{11,}", rel):
        n = len(corrida)
        if raizes8:
            for i in range(n - 13):
                if (corrida[i:i + 8] in raizes8
                        and _cnpj_valido(corrida[i:i + 14])):
                    return True
        if docs11:
            for i in range(n - 10):
                if corrida[i:i + 11] in docs11:
                    return True
    return False


def carregar_empresas_detalhado(caminho):
    """Como carregar_lista_empresas, mas preservando o par CNPJ↔razão de cada
    linha, para saber QUAL CNPJ é de QUAL empresa:
    -> [{"raizes": {raiz8...}, "nomes": {chave...}}]"""
    entradas = []
    with open(caminhos.longo(caminho), encoding="utf-8", errors="ignore") as f:
        for linha in f:
            linha = linha.split("#", 1)[0].strip()
            if not linha:
                continue
            raizes = set()
            for trecho in re.findall(r"[\d./-]{11,}", linha):
                d = re.sub(r"\D", "", trecho)
                if len(d) == 14:
                    raizes.add(d[:8])
            chave = _nome_chave(re.sub(r"[\d./-]{11,}", " ", linha))
            if raizes or chave:
                entradas.append({"raizes": raizes,
                                 "nomes": {chave} if chave else set()})
    return entradas


def _alvo_da_empresa(nome_pasta, entradas):
    """Casa o nome da pasta da empresa com as linhas da lista.
    -> (raizes_da_empresa, nomes_da_empresa, encontrada_na_lista)"""
    raizes, nomes = set(), set()
    achou = False
    for e in entradas:
        if e["nomes"] and _nome_bate(nome_pasta, e["nomes"]):
            raizes |= e["raizes"]
            nomes |= e["nomes"]
            achou = True
    chave = _nome_chave(nome_pasta)
    if chave:
        nomes.add(chave)
    return raizes, nomes, achou


def _raizes_no_texto(texto):
    """CNPJs citados num texto (raiz 8, dígitos verificadores conferidos) —
    aceita '12.345.678/0001-95', corrido, e dentro da chave de acesso."""
    compacto = re.sub(r"(?<=\d)[ .\-/](?=\d)", "", texto)
    achadas = set()
    for corrida in re.findall(r"\d{14,}", compacto):
        for i in range(len(corrida) - 13):
            d = corrida[i:i + 14]
            if _cnpj_valido(d):
                achadas.add(d[:8])
    return achadas


def _texto_documento(caminho, max_paginas=3):
    """Texto legível de um documento local (XML/TXT direto; PDF pelas
    primeiras páginas). None/vazio = sem texto (scan, imagem, outro tipo)."""
    nome = str(caminho).lower()
    try:
        if nome.endswith((".xml", ".txt")):
            with open(caminhos.longo(caminho), encoding="utf-8", errors="ignore") as f:
                return f.read(400_000)
        if nome.endswith(".pdf"):
            from pypdf import PdfReader
            partes = []
            for pagina in PdfReader(caminhos.longo(caminho)).pages[:max_paginas]:
                partes.append(pagina.extract_text() or "")
            return "\n".join(partes)
    except Exception:
        return None
    return None


def _veredito_documento(caminho, raizes_alvo, nomes_alvo, raizes_lista):
    """O documento é da empresa? -> 'da' | 'outra:<raiz8>' | 'sem'
    (sem = ilegível ou sem identificação: vale a pasta)."""
    texto = _texto_documento(caminho)
    if not texto:
        return "sem"
    achadas = _raizes_no_texto(texto)
    if achadas & raizes_alvo:
        return "da"
    if nomes_alvo:
        tn = " " + re.sub(r"[^a-z0-9]+", " ", _normalizar(texto)) + " "
        for nome in nomes_alvo:
            if nome and f" {nome} " in tn:
                return "da"
    outras = (achadas & raizes_lista) - raizes_alvo
    if outras:
        return "outra:" + sorted(outras)[0]
    return "sem"


def _veredito_cacheado(origem_spec, info, confere, novos):
    """Veredito com memória (caminho+tamanho+mtime): reanalisar não relê
    documentos já conferidos."""
    tipo, caminho = classificar(origem_spec)
    if tipo != "local":
        return "sem"
    cache = confere.get("cache")
    if cache:
        v = cache.obter(origem_spec, info["tamanho"], info.get("mtime"))
        if v is not None:
            return v
    v = _veredito_documento(caminho, confere["raizes_alvo"],
                            confere["nomes_alvo"], confere["raizes_lista"])
    if cache:
        novos.append((origem_spec, info["tamanho"], info.get("mtime") or 0, v))
        if len(novos) >= 500:
            cache.salvar_lote(novos)
            novos.clear()
    return v


def _pastas_fora_da_lista_no_destino(destino, filtro_docs, filtro_nomes,
                                     casar_por_cnpj=True):
    """Checklist de limpeza: pastas na raiz do DESTINO que não casam com a
    lista — sobras de rodadas antigas, para o usuário apagar no Explorer."""
    if not (filtro_docs or filtro_nomes):
        return []
    tipo, caminho = classificar(destino)
    if tipo != "local":
        return []
    try:
        with os.scandir(caminhos.longo(caminho)) as listagem:
            topos = [e.name for e in listagem if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    estranhas = []
    for nome in topos:
        if filtro_nomes and _nome_bate(nome, filtro_nomes):
            continue
        if (casar_por_cnpj and filtro_docs
                and _bate_documentos(nome, {d[:8] for d in filtro_docs if len(d) == 14},
                                     {d for d in filtro_docs if len(d) == 11})):
            continue
        estranhas.append(nome)
    return sorted(estranhas)


def _subpasta(pasta, nome):
    tipo, caminho = classificar(pasta)
    if tipo == "nuvem":
        return "onedrive:/" + (caminho + "/" + nome).strip("/")
    return os.path.join(caminho, nome)


def analisar_notas(graph, origem, destino, anos=6, formato="{ano}/{mes:02d}", hoje=None,
                   cancelado=None, progresso=None, conferir_arquivo=False,
                   cache_periodos=None, leituras_paralelas=16, palavras_apoio=None,
                   emitir=None, filtro_docs=None, filtro_nomes=None,
                   casar_por_cnpj=True):
    """Com origem local cheia de subpastas (uma por empresa), processa um lote
    por vez: memória pequena e constante, progresso por empresa. `emitir`,
    quando dado, recebe os itens de cada lote (gravação aos poucos)."""
    tipo_origem, caminho_origem = classificar(origem)
    subpastas = []
    soltos = []
    if tipo_origem == "local":
        try:
            with os.scandir(caminhos.longo(caminho_origem)) as listagem:
                for entrada in listagem:
                    if entrada.is_dir(follow_symlinks=False):
                        subpastas.append(entrada.name)
                    else:
                        soltos.append(entrada.name)
        except OSError:
            subpastas = []
    # lotes só quando as subpastas são empresas (nome sem período): se o
    # primeiro nível for de anos/meses, dividir quebraria a leitura do período
    if (tipo_origem != "local" or len(subpastas) <= 1
            or any(ano_mes_do_texto(n) != (None, None) for n in subpastas)):
        resumo, itens = _analisar_notas_pasta(
            graph, origem, destino, anos, formato, hoje, cancelado, progresso,
            conferir_arquivo, cache_periodos, leituras_paralelas, palavras_apoio,
            filtro_docs=filtro_docs if casar_por_cnpj else None,
            filtro_nomes=filtro_nomes,
            filtro_escopo="primeiro_nivel")
        estranhas = _pastas_fora_da_lista_no_destino(
            destino, filtro_docs, filtro_nomes, casar_por_cnpj)
        if estranhas:
            resumo["pastas_no_destino_fora_da_lista"] = \
                f"{len(estranhas)} → " + " · ".join(estranhas[:25])
        if emitir:
            emitir(itens)
            itens = []
        return resumo, itens

    totais = {}
    todos = []
    bytes_a_copiar = 0
    ignoradas_nomes = []
    somas_erradas = []
    estranhas_no_destino = _pastas_fora_da_lista_no_destino(
        destino, filtro_docs, filtro_nomes, casar_por_cnpj)
    for n, nome in enumerate(sorted(subpastas), start=1):
        if cancelado:
            cancelado()
        def progresso_lote(dados, _n=n, _nome=nome):
            dados = dict(dados)
            dados["fase"] = (f"empresa {_n} de {len(subpastas)} ({_nome}) — "
                             + str(dados.get("fase", "")))
            _info(progresso, **dados)

        # empresa casada pelo NOME da pasta entra direto; sem casar pelo nome,
        # ainda pode casar pelo CNPJ/CPF nos caminhos (quando habilitado —
        # na ENTRADA o CNPJ é do fornecedor e não identifica a empresa)
        entra_pelo_nome = bool(filtro_nomes) and _nome_bate(nome, filtro_nomes)
        if ((filtro_docs or filtro_nomes) and not entra_pelo_nome
                and not casar_por_cnpj):
            ignoradas_nomes.append(nome)
            totais["pastas_ignoradas_pelo_filtro"] = \
                totais.get("pastas_ignoradas_pelo_filtro", 0) + 1
            continue
        r, itens = _analisar_notas_pasta(
            graph, _subpasta(origem, nome), _subpasta(destino, nome),
            anos, formato, hoje, cancelado, progresso_lote,
            conferir_arquivo, cache_periodos, leituras_paralelas, palavras_apoio,
            filtro_docs=None if entra_pelo_nome else filtro_docs,
            filtro_escopo="pasta_inteira")
        if entra_pelo_nome and (filtro_docs or filtro_nomes):
            totais["pastas_de_empresa_na_lista"] = \
                totais.get("pastas_de_empresa_na_lista", 0) + 1
        for chave, valor in r.items():
            if isinstance(valor, int) and chave != "anos":
                totais[chave] = totais.get(chave, 0) + valor
        if r.get("pastas_ignoradas_pelo_filtro"):
            ignoradas_nomes.append(nome)
        if "ATENÇÃO" in str(r.get("conferencia_da_soma", "")):
            somas_erradas.append(nome)
        bytes_a_copiar += sum(i["tamanho"] or 0 for i in itens if i["acao"] == "copiar")
        if emitir:
            emitir(itens)
        else:
            todos += itens
    extras_soltos = [{"acao": "manual", "origem": _subpasta(origem, nome), "tamanho": None,
                      "detalhe": "arquivo solto na raiz da origem — revisar"}
                     for nome in sorted(soltos)]
    if extras_soltos:
        if emitir:
            emitir(extras_soltos)
        else:
            todos += extras_soltos
    hoje = hoje or date.today()
    corte = (hoje.year - int(anos), hoje.month)
    resumo = {"origem": origem, "destino": destino, "anos": int(anos),
              "empresas_processadas": len(subpastas),
              "periodo_considerado": f"de {corte[1]:02d}/{corte[0]} "
                                     f"até {hoje.month:02d}/{hoje.year}",
              "soltos_na_raiz": len(extras_soltos),
              "volume_a_copiar": _volume(bytes_a_copiar)}
    resumo.update(totais)
    resumo["conferencia_da_soma"] = ("confere ✓" if not somas_erradas
                                     else "ATENÇÃO nas empresas: " + ", ".join(somas_erradas[:10]))
    if estranhas_no_destino:
        resumo["pastas_no_destino_fora_da_lista"] = \
            f"{len(estranhas_no_destino)} → " + " · ".join(estranhas_no_destino[:25])
    if filtro_docs and ignoradas_nomes:
        resumo["exemplos_de_pastas_ignoradas"] = " · ".join(sorted(ignoradas_nomes)[:25])
    return resumo, todos


def _analisar_notas_pasta(graph, origem, destino, anos=6, formato="{ano}/{mes:02d}",
                          hoje=None, cancelado=None, progresso=None,
                          conferir_arquivo=False, cache_periodos=None,
                          leituras_paralelas=16, palavras_apoio=None,
                          filtro_docs=None, filtro_nomes=None,
                          filtro_escopo="primeiro_nivel"):
    # arquivo de apoio (não é NF) acompanha a pasta da empresa em que está:
    # o período vem da pasta e a data interna não conta como divergência
    palavras_apoio = [_normalizar(p) for p in
                      (PALAVRAS_APOIO if palavras_apoio is None else palavras_apoio) if p]
    hoje = hoje or date.today()
    corte = (hoje.year - int(anos), hoje.month)
    tipo_origem, _co = classificar(origem)
    if conferir_arquivo and tipo_origem == "nuvem":
        raise ValueError("a conferência da data dentro da nota exige pasta de ORIGEM local "
                         "(ler cada nota da nuvem baixaria todos os arquivos)")
    _info(progresso, fase="varrendo a pasta de origem")
    arquivos, _ = varrer_qualquer(graph, origem, cancelado=cancelado, progresso=progresso)

    # filtro por lista de empresas: só entram pastas cujos caminhos carregam
    # um CNPJ/CPF da lista (as subpastas das notas trazem o documento no nome)
    pastas_correspondidas = pastas_ignoradas = ignorados_filtro = sem_empresa = 0
    exemplos_ignoradas = []
    topos_periodo = set()
    if filtro_docs or (filtro_nomes and filtro_escopo == "primeiro_nivel"):
        raizes8 = {d[:8] for d in (filtro_docs or ()) if len(d) == 14}
        docs11 = {d for d in (filtro_docs or ()) if len(d) == 11}
        if filtro_escopo == "pasta_inteira":
            _info(progresso, fase="conferindo a empresa contra a lista")
            if not any(_bate_documentos(rel, raizes8, docs11) for rel in arquivos):
                return ({"arquivos_na_origem": len(arquivos), "a_copiar": 0,
                         "pastas_ignoradas_pelo_filtro": 1,
                         "arquivos_ignorados_pelo_filtro": len(arquivos)}, [])
            pastas_correspondidas = 1
        else:
            _info(progresso, fase="separando as empresas da lista")
            todos_nomes = {rel.split("/", 1)[0] for rel in arquivos}
            # pasta de primeiro nível que é período (2021, 05-2023...) não é
            # empresa: não entra pelo filtro — fica para decisão humana
            topos_periodo = {t for t in todos_nomes
                             if ano_mes_do_texto(t) != (None, None)}
            topos_ok = {t for t in todos_nomes - topos_periodo
                        if filtro_nomes and _nome_bate(t, filtro_nomes)}
            for rel in arquivos:
                topo = rel.split("/", 1)[0]
                if (topo not in topos_ok and topo not in topos_periodo
                        and _bate_documentos(rel, raizes8, docs11)):
                    topos_ok.add(topo)
            todos_topos = todos_nomes - topos_periodo
            pastas_correspondidas = len(topos_ok)
            pastas_ignoradas = len(todos_topos - topos_ok)
            exemplos_ignoradas = sorted(todos_topos - topos_ok)[:25]
            sem_empresa = sum(1 for rel in arquivos
                              if rel.split("/", 1)[0] in topos_periodo)
            antes = len(arquivos)
            arquivos = {rel: info for rel, info in arquivos.items()
                        if rel.split("/", 1)[0] in topos_ok}
            ignorados_filtro = antes - len(arquivos)

    _info(progresso, fase="varrendo a pasta de destino")
    existentes, _ = varrer_qualquer(graph, destino, vazio_se_faltar=True,
                                    cancelado=cancelado, progresso=progresso)
    # o Windows não diferencia maiúsculas: a conferência também não pode
    existentes_cf = {k.casefold(): v for k, v in existentes.items()}

    # período da pasta calculado uma vez por diretório (não por arquivo)
    periodo_por_dir = {}

    def _periodo_da_pasta(rel):
        d = posixpath.dirname(rel)
        if d not in periodo_por_dir:
            periodo_por_dir[d] = periodo_do_caminho(d.split("/")) if d else None
        return periodo_por_dir[d]

    emissoes = {}
    if conferir_arquivo:
        # só lê por dentro quem PODE entrar na janela: nota cuja pasta já diz
        # que está fora do período seria descartada depois — não se lê à toa
        a_ler = {rel: info for rel, info in arquivos.items()
                 if not (_periodo_da_pasta(rel) and _periodo_da_pasta(rel) < corte)}
        emissoes = _ler_emissoes(origem, a_ler, cache_periodos,
                                 int(leituras_paralelas), cancelado, progresso)

    inicio_fase = time.time()
    itens = []
    fora_do_periodo = ja_no_destino = feitos = lidas_na_nota = divergentes = 0
    apoios_pela_pasta = duplicados = renomeados = 0
    ocupacoes = {}
    for rel, info in sorted(arquivos.items()):
        if cancelado:
            cancelado()
        feitos += 1
        if feitos % 500 == 0:
            _info(progresso, fase="classificando as notas",
                  feitos=feitos, total=len(arquivos), inicio_fase=inicio_fase)
        partes = rel.split("/")
        periodo_pasta = _periodo_da_pasta(rel)
        if not periodo_pasta:
            a, m = ano_mes_do_texto(partes[-1])
            periodo_pasta = (a, m) if a and m else None
        spec_origem = _spec(origem, rel)
        lido = emissoes.get(rel)
        periodo_nota = lido if isinstance(lido, tuple) else None
        if periodo_nota:
            lidas_na_nota += 1
        nome_norm = _normalizar(partes[-1])
        e_apoio = any(p in nome_norm for p in palavras_apoio)
        if e_apoio and periodo_pasta:
            periodo_nota = None
            apoios_pela_pasta += 1
        # a pasta da empresa manda: quando ela indica o período, o arquivo vai
        # para aquele mês; emissão interna divergente vira auditoria, não bloqueio
        auditoria = ""
        if periodo_nota and periodo_pasta and periodo_nota != periodo_pasta:
            divergentes += 1
            auditoria = (f" (emissão interna {periodo_nota[1]:02d}/{periodo_nota[0]}"
                         " diverge — copiado pela pasta)")
        periodo = periodo_pasta or periodo_nota
        if not periodo:
            onde = ("nem dentro da nota nem no caminho" if conferir_arquivo else "no caminho")
            itens.append({"acao": "manual", "origem": spec_origem, "tamanho": info["tamanho"],
                          "detalhe": f"período (mês/ano) não identificado {onde}"})
            continue
        ano, mes = periodo
        if (ano, mes) < corte:
            fora_do_periodo += 1
            continue
        sub = formato.format(ano=ano, mes=mes, mes_nome=MESES_NOMES[mes])
        # a posição das subpastas é respeitada: o que vem ANTES do período
        # (a empresa) fica antes do ano/mês; o que vem DEPOIS (Cancelada,
        # Importados...) fica dentro do mês — nada colide, nada se perde
        pastas = partes[:-1]
        indices_periodo = [i for i, c in enumerate(pastas)
                           if ano_mes_do_texto(c) != (None, None)]
        corte_prefixo = indices_periodo[0] if indices_periodo else len(pastas)
        prefixo = pastas[:corte_prefixo]
        extras = [c for c in pastas[corte_prefixo:] if ano_mes_do_texto(c) == (None, None)]
        rel_destino = "/".join(prefixo + [sub.strip("/")] + extras + [partes[-1]])
        # cada origem que aponta para o mesmo destino ganha a sua vaga, em ordem:
        # a 1ª fica com o nome original, a 2ª com " (2)", e assim por diante —
        # nota fiscal não se descarta, nem em duplicidade
        chave = rel_destino.casefold()
        anteriores = ocupacoes.setdefault(chave, [])
        vez = len(anteriores) + 1
        base_rel = rel_destino
        while True:
            rel_tent = base_rel if vez == 1 else _com_sufixo(base_rel, vez)
            ja = existentes_cf.get(rel_tent.casefold())
            if ja and ja["tamanho"] != info["tamanho"]:
                vez += 1
                continue
            break
        anteriores.append((spec_origem, info["tamanho"]))
        if ja:  # a vaga desta origem já está preenchida no destino, mesmo tamanho
            ja_no_destino += 1
            continue
        observacao_nome = ""
        if vez > 1:
            primeiro = anteriores[0]
            identico = (primeiro[1] == info["tamanho"]
                        and _conteudo_igual(primeiro[0], spec_origem))
            rotulo = "duplicado idêntico" if identico else "nome repetido"
            observacao_nome = f' — {rotulo}: vai como "{posixpath.basename(rel_tent)}"'
            if identico:
                duplicados += 1
            else:
                renomeados += 1
        rel_destino = rel_tent
        spec_destino = _spec(destino, rel_destino)
        if e_apoio and periodo_pasta:
            base_periodo = "arquivo de apoio — acompanha a pasta"
        elif periodo_pasta:
            base_periodo = "pela pasta"
        else:
            base_periodo = "emissão lida na nota"
        detalhe = f"{mes:02d}/{ano}"
        if conferir_arquivo:
            detalhe += f" — {base_periodo}"
        detalhe += auditoria + observacao_nome
        itens.append({"acao": "copiar", "origem": spec_origem, "destino": spec_destino,
                      "tamanho": info["tamanho"], "detalhe": detalhe})

    resumo = {
        "origem": origem, "destino": destino, "anos": int(anos),
        "periodo_considerado": f"de {corte[1]:02d}/{corte[0]} até {hoje.month:02d}/{hoje.year}",
        "arquivos_na_origem": len(arquivos),
        "a_copiar": sum(1 for i in itens if i["acao"] == "copiar"),
        "ja_no_destino": ja_no_destino,
        "fora_do_periodo": fora_do_periodo,
        "sem_periodo_identificado": sum(1 for i in itens if i["acao"] == "manual"),
        "atencao": sum(1 for i in itens if i["acao"] == "atencao"),
        "volume_a_copiar": _volume(sum(i["tamanho"] or 0 for i in itens
                                       if i["acao"] == "copiar")),
    }
    if conferir_arquivo:
        resumo["emissao_lida_dentro_da_nota"] = lidas_na_nota
        resumo["emissao_divergente_copiada_pela_pasta"] = divergentes
    if apoios_pela_pasta:
        resumo["arquivos_de_apoio_pela_pasta"] = apoios_pela_pasta
    if duplicados:
        resumo["duplicados_identicos_copiados_com_sufixo"] = duplicados
    if renomeados:
        resumo["renomeados_por_nome_repetido"] = renomeados
    # selo de auditoria: cada arquivo processado precisa estar numa e só
    # numa categoria — a soma tem que fechar
    contabilizados = fora_do_periodo + ja_no_destino + len(itens)
    diferenca = len(arquivos) - contabilizados
    resumo["conferencia_da_soma"] = ("confere ✓" if diferenca == 0
                                     else f"ATENÇÃO: diferença de {diferenca} arquivos")
    if filtro_docs or filtro_nomes:
        resumo["pastas_de_empresa_na_lista"] = pastas_correspondidas
        resumo["pastas_ignoradas_pelo_filtro"] = pastas_ignoradas
        resumo["arquivos_ignorados_pelo_filtro"] = ignorados_filtro
        if exemplos_ignoradas:
            resumo["exemplos_de_pastas_ignoradas"] = " · ".join(exemplos_ignoradas)
        if sem_empresa:
            resumo["arquivos_sem_pasta_de_empresa"] = sem_empresa
            resumo["pastas_de_periodo_na_raiz"] = " · ".join(sorted(topos_periodo)[:15])
    return resumo, itens
