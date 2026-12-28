from datetime import date
from pathlib import Path

import pytest

import situacoes


# ---------- período (mês/ano) a partir de pastas ----------

@pytest.mark.parametrize("texto, esperado", [
    ("2023-05", (2023, 5)),
    ("2023.05", (2023, 5)),
    ("202305", (2023, 5)),
    ("05-2023", (2023, 5)),
    ("052023", (2023, 5)),
    ("05.2023", (2023, 5)),
    ("Maio 2023", (2023, 5)),
    ("maio de 2023", (2023, 5)),
    ("MAIO-2023", (2023, 5)),
    ("Março 2021", (2021, 3)),
    ("marco_2021", (2021, 3)),
    ("2023 - Maio", (2023, 5)),
    ("NF dez 2024", (2024, 12)),
])
def test_ano_e_mes_juntos(texto, esperado):
    assert situacoes.ano_mes_do_texto(texto) == esperado


@pytest.mark.parametrize("texto, ano, mes", [
    ("Notas 2023", 2023, None),
    ("05 - Maio", None, 5),
    ("Maio", None, 5),
    ("05", None, 5),
    ("Fornecedores", None, None),
    ("Sabor do Mar", None, None),     # "Mar" aqui é o oceano, não março
    ("Comercial Maio e Filhos", None, None),
    ("20230512", None, None),   # parece data com dia: não arriscar
    ("Sala 13", None, None),
])
def test_partes_soltas(texto, ano, mes):
    assert situacoes.ano_mes_do_texto(texto) == (ano, mes)


def test_periodo_combinando_pastas_do_caminho():
    assert situacoes.periodo_do_caminho(["2023", "05 - Maio"]) == (2023, 5)
    assert situacoes.periodo_do_caminho(["Notas", "2023", "Maio"]) == (2023, 5)
    assert situacoes.periodo_do_caminho(["2023-05"]) == (2023, 5)
    assert situacoes.periodo_do_caminho(["Clientes", "Acme"]) is None
    assert situacoes.periodo_do_caminho(["2023"]) is None  # só o ano não basta


# ---------- classificação local x nuvem ----------

def test_classificar_caminhos():
    assert situacoes.classificar("F:\\Artecon Recibo\\RESTORE") == ("local", "F:\\Artecon Recibo\\RESTORE")
    assert situacoes.classificar("onedrive:/Artecon Recibo/RESTORE") == ("nuvem", "Artecon Recibo/RESTORE")
    assert situacoes.classificar(
        "C:\\Artecon\\DF - one drive\\OneDrive - Artecon Artes Contábeis\\Notas\\2023"
    ) == ("nuvem", "Notas/2023")
    assert situacoes.classificar(
        "C:\\Artecon\\DF - one drive\\OneDrive - Artecon Artes Contábeis\\"
    ) == ("nuvem", "")
    assert situacoes.classificar(
        "local:C:\\Artecon\\DF - one drive\\OneDrive - Artecon Artes Contábeis\\Notas"
    ) == ("local", "C:\\Artecon\\DF - one drive\\OneDrive - Artecon Artes Contábeis\\Notas")


# ---------- comparação entre pastas locais ----------

def _criar(base: Path, rel: str, conteudo: bytes):
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(conteudo)


def test_comparacao_local(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _criar(a, "igual.txt", b"x" * 10)
    _criar(b, "igual.txt", b"x" * 10)
    _criar(a, "so_em_a.txt", b"aaa")
    _criar(b, "sub/so_em_b.txt", b"bbb")
    _criar(a, "difere.txt", b"1234")
    _criar(b, "difere.txt", b"12345")
    _criar(a, "mesmo_tamanho.txt", b"abcd")
    _criar(b, "mesmo_tamanho.txt", b"abce")

    resumo, itens = situacoes.analisar_comparacao(None, str(a), str(b), "ambas")
    por_acao = {}
    for i in itens:
        por_acao.setdefault(i["acao"], []).append(i)
    assert resumo["iguais_nas_duas"] == 1
    assert resumo["faltando_copiar"] == 2
    assert len(por_acao["atencao"]) == 2
    assert any("so_em_a" in i["origem"] for i in por_acao["copiar"])
    assert any("so_em_b" in i["origem"] for i in por_acao["copiar"])


def test_comparacao_direcao_unica(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _criar(a, "so_em_a.txt", b"aaa")
    _criar(b, "so_em_b.txt", b"bbb")
    resumo, itens = situacoes.analisar_comparacao(None, str(a), str(b), "a_para_b")
    copiar = [i for i in itens if i["acao"] == "copiar"]
    assert len(copiar) == 1 and "so_em_a" in copiar[0]["origem"]
    assert any(i["acao"] == "informativo" for i in itens)


def test_corrigido_a_completa_b(tmp_path):
    # A = fonte dos arquivos; B = referência: a régua é o 1º nível (categorias)
    a, b, c = tmp_path / "A", tmp_path / "B", tmp_path / "Corrigido"
    _criar(b, "Guias/2024/05/g1.pdf", b"igual")
    _criar(b, "Guias/2024/05/g2.pdf", b"versao B")
    (b / "DIRF").mkdir()                                  # categoria VAZIA em B
    _criar(a, "Guias/2024/05/g1.pdf", b"igual")
    _criar(a, "Guias/2024/05/g2.pdf", b"versao A!!")      # diverge
    _criar(a, "Guias/2025/07/g3.pdf", b"faltava")         # ano novo dentro de Guias
    _criar(a, "DIRF/2022/d1.pdf", b"categoria vazia ok")  # DIRF existe em B (vazia)
    _criar(a, "Alvaras/2024/05/a1.pdf", b"categoria nova")  # pasta só de A: fica de fora

    resumo, itens = situacoes.analisar_corrigido(None, str(a), str(b), str(c))
    assert resumo["iguais_ja_na_referencia"] == 1
    # Corrigido = TODA a base de B (g1, g2) + faltantes de A (d1, g2 (2), g3);
    # Alvaras só existe em A: NÃO entra, mas o resumo conta e dá exemplos
    assert resumo["base_da_referencia_a_copiar"] == 2
    assert resumo["faltantes_de_a_a_copiar"] == 3
    assert resumo["a_copiar"] == 5
    assert resumo["salvos_em_dobro_por_divergencia"] == 1
    assert resumo["pastas_novas_de_a_levadas"] == 0
    assert resumo["pastas_de_a_fora_do_b"] == 1
    assert resumo["arquivos_de_a_fora_do_b"] == 1
    assert "Alvaras" in resumo["exemplos_de_pastas_de_a_fora_do_b"]
    destinos = sorted(i["destino"].replace("\\", "/") for i in itens if i["acao"] == "copiar")
    assert destinos[0].endswith("Corrigido/DIRF/2022/d1.pdf")
    assert destinos[1].endswith("Corrigido/Guias/2024/05/g1.pdf")
    assert destinos[2].endswith("Corrigido/Guias/2024/05/g2 (2).pdf")
    assert destinos[3].endswith("Corrigido/Guias/2024/05/g2.pdf")
    assert destinos[4].endswith("Corrigido/Guias/2025/07/g3.pdf")
    # o Corrigido espelha TODAS as pastas de 1º nível de B (Guias e DIRF)
    criar = sorted(i["destino"].replace("\\", "/") for i in itens
                   if i["acao"] == "criar_pasta")
    assert len(criar) == 2 and criar[0].endswith("Corrigido/DIRF")

    # com a caixinha "levar pastas novas" ligada, Alvaras vai junto (modo antigo)
    resumo_n, itens_n = situacoes.analisar_corrigido(
        None, str(a), str(b), str(c), levar_pastas_novas=True)
    assert resumo_n["a_copiar"] == 6
    assert resumo_n["pastas_novas_de_a_levadas"] == 1
    assert "Alvaras" in resumo_n["exemplos_de_pastas_novas_de_a"]
    assert "pastas_de_a_fora_do_b" not in resumo_n
    a1 = next(i for i in itens_n if i["destino"].replace("\\", "/")
              .endswith("Alvaras/2024/05/a1.pdf"))
    assert "pasta nova de A" in a1["detalhe"]

    # executa (modo padrão) e reanalisa: nada a copiar/criar na segunda passada
    for i in itens:
        if i["acao"] == "copiar":
            situacoes.copiar_item(None, i["origem"], i["destino"])
        elif i["acao"] == "criar_pasta":
            situacoes.criar_pasta_destino(None, i["destino"])
    resumo2, itens2 = situacoes.analisar_corrigido(None, str(a), str(b), str(c))
    assert resumo2["a_copiar"] == 0
    assert resumo2["ja_no_corrigido"] == 5
    assert resumo2["pastas_da_estrutura_a_criar"] == 0
    import os as _os
    assert sorted(_os.listdir(c)) == ["DIRF", "Guias"]


def test_corrigido_por_empresa(tmp_path):
    a, b, c = tmp_path / "Declaracoes A", tmp_path / "Declaracoes B", tmp_path / "Corr"
    # EMPRESA 1 existe nas duas: base de B + faltante de A
    _criar(b, "EMPRESA 1/Guias/2024/05/g1.pdf", b"base")
    _criar(a, "EMPRESA 1/Guias/2024/05/g2.pdf", b"faltava")
    # EMPRESA 1 também tem uma pasta que só existe no A dela: fica de fora
    _criar(a, "EMPRESA 1/Extra/2024/x.pdf", b"fora da regua")
    # EMPRESA 2 só em A: entra inteira (nova)
    _criar(a, "EMPRESA 2/DIRF/2023/d1.pdf", b"nova")
    # EMPRESA 3 só em B: entra pela base
    _criar(b, "EMPRESA 3/RH/2022/r1.pdf", b"so base")

    emitidos = []
    resumo, rest = situacoes.analisar_corrigido_por_empresa(
        None, str(a), str(b), str(c), emitir=emitidos.extend)
    assert rest == []
    assert resumo["empresas_processadas"] == 3
    assert resumo["a_copiar"] == 4
    destinos = sorted(i["destino"].replace("\\", "/") for i in emitidos
                      if i["acao"] == "copiar")
    assert destinos[0].endswith("Corr/EMPRESA 1/Guias/2024/05/g1.pdf")
    assert destinos[1].endswith("Corr/EMPRESA 1/Guias/2024/05/g2.pdf")
    assert destinos[2].endswith("Corr/EMPRESA 2/DIRF/2023/d1.pdf")
    assert destinos[3].endswith("Corr/EMPRESA 3/RH/2022/r1.pdf")
    assert "EMPRESA 2" in resumo.get("empresas_com_pastas_novas_de_a", "")
    # a pasta Extra da EMPRESA 1 ficou de fora, com aviso no resumo
    assert resumo["pastas_de_a_fora_do_b"] == 1
    assert resumo["arquivos_de_a_fora_do_b"] == 1
    assert "EMPRESA 1" in resumo["empresas_com_pastas_fora_do_b"]
    assert not any("Extra" in d for d in destinos)


def test_corrigido_conferindo_empresa(tmp_path):
    # CNPJs de teste com dígitos verificadores válidos
    CNPJ_UM, CNPJ_DOIS = "11222333000181", "44333222000100"
    lista = tmp_path / "empresas.txt"
    lista.write_text(f"{CNPJ_UM} EMPRESA UM COMERCIO LTDA\n"
                     f"{CNPJ_DOIS} EMPRESA DOIS TRANSPORTES LTDA\n",
                     encoding="utf-8")
    entradas = situacoes.carregar_empresas_detalhado(str(lista))
    assert len(entradas) == 2 and "11222333" in entradas[0]["raizes"]

    a = tmp_path / "A" / "EMPRESA UM COMERCIO LTDA"
    b = tmp_path / "B" / "EMPRESA UM COMERCIO LTDA"
    c = tmp_path / "C" / "EMPRESA UM COMERCIO LTDA"
    (b / "Guias").mkdir(parents=True)
    _criar(a, "Guias/2024/cnpj_formatado.txt",
           "DARF — CNPJ 11.222.333/0001-81 competencia 04/2024".encode())
    _criar(a, "Guias/2024/de_outra.txt",
           f"Guia da outra: CNPJ {CNPJ_DOIS}".encode())
    _criar(a, "Guias/2024/pelo_nome.txt",
           "recibo de EMPRESA UM COMERCIO LTDA, sem cnpj no texto".encode())
    _criar(a, "Guias/2024/scan.bin", b"\x00\x01\x02")  # ilegível: vale a pasta

    resumo, itens = situacoes.analisar_corrigido(
        None, str(a), str(b), str(c), tolerar_faltas=True,
        conferir_empresa={"entradas": entradas, "cache": None})
    copiados = sorted(i["origem"] for i in itens if i["acao"] == "copiar")
    assert len(copiados) == 3 and not any("de_outra" in o for o in copiados)
    assert resumo["fora_por_ser_de_outra_empresa"] == 1
    assert resumo["sem_identificacao_copiados_pela_pasta"] == 1
    info = next(i for i in itens if i["acao"] == "informativo")
    assert "de_outra" in info["origem"] and "44333222" in info["detalhe"]

    # empresa que não está na lista: sem conferência, tudo entra, com aviso
    a2 = tmp_path / "A" / "DESCONHECIDA SA"
    b2 = tmp_path / "B" / "DESCONHECIDA SA"
    (b2 / "Guias").mkdir(parents=True)
    _criar(a2, "Guias/x.txt", f"CNPJ {CNPJ_DOIS}".encode())
    r2, its2 = situacoes.analisar_corrigido(
        None, str(a2), str(b2), str(tmp_path / "C" / "DESCONHECIDA SA"),
        tolerar_faltas=True,
        conferir_empresa={"entradas": entradas, "cache": None})
    assert r2["a_copiar"] == 1
    assert "sem conferência" in r2["conferencia_de_empresa"]


def test_nome_nuvem():
    # o OneDrive recusa espaço nas pontas e ponto final em cada nível
    assert situacoes._nome_nuvem("Rescisões /Rescisão Roberto ./Demissional.pdf") \
        == "Rescisões/Rescisão Roberto/Demissional.pdf"
    assert situacoes._nome_nuvem("ok/já limpo.pdf") == "ok/já limpo.pdf"
    assert situacoes._nome_nuvem(" a /b./c.JPG") == "a/b/c.JPG"
    # invisíveis: espaço de largura zero some, espaço rígido vira comum
    assert situacoes._nome_nuvem("Recal\u200b/Demo\u00a0FPAS.pdf") == "Recal/Demo FPAS.pdf"


def test_raizes_no_texto():
    t = "nota com chave 35240411222333000181550010000012341000012345 e tomador 44.333.222/0001-00"
    achadas = situacoes._raizes_no_texto(t)
    assert "11222333" in achadas and "44333222" in achadas
    assert situacoes._raizes_no_texto("pedido 12345678901234 sem dv valido") == set()


def test_copiar_item_local_nao_sobrescreve(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _criar(a, "novo.txt", b"abc")
    situacoes.copiar_item(None, str(a / "novo.txt"), str(b / "sub" / "novo.txt"))
    assert (b / "sub" / "novo.txt").read_bytes() == b"abc"
    with pytest.raises(RuntimeError, match="sobrescrito"):
        situacoes.copiar_item(None, str(a / "novo.txt"), str(b / "sub" / "novo.txt"))


# ---------- notas por ano/mês ----------

def test_notas_local(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    _criar(origem, "2019/12/antiga.pdf", b"velha")
    _criar(origem, "2020/11/no_limite.pdf", b"ok1")
    _criar(origem, "2021/Maio/dentro.pdf", b"ok2")
    _criar(origem, "2026/05 - Maio/recente.pdf", b"ok3")
    _criar(origem, "diversos/sem_data.pdf", b"????")
    _criar(destino, "2021/05/dentro.pdf", b"ok2")  # já organizada

    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26))

    assert resumo["periodo_considerado"] == "de 11/2020 até 11/2026"
    assert resumo["fora_do_periodo"] == 1
    assert resumo["ja_no_destino"] == 1
    assert resumo["sem_periodo_identificado"] == 1
    copiar = sorted(i["destino"].replace("\\", "/") for i in itens if i["acao"] == "copiar")
    assert len(copiar) == 2
    assert copiar[0].endswith("destino/2020/11/no_limite.pdf")
    assert copiar[1].endswith("destino/2026/05/recente.pdf")


def test_comparacao_destino_inexistente_em_direcao_unica(tmp_path):
    a, b = tmp_path / "nao_existe", tmp_path / "b"
    _criar(b, "x.txt", b"abc")
    resumo, itens = situacoes.analisar_comparacao(None, str(a), str(b), "b_para_a")
    assert resumo["faltando_copiar"] == 1
    assert "será criada" in resumo["observacao"]
    with pytest.raises(ValueError, match="não encontrada"):
        situacoes.analisar_comparacao(None, str(a), str(b), "ambas")


class _NuvemFalsa:
    """OneDrive de mentira para os testes: pastas pedidas -> arquivos."""

    def __init__(self, pastas):
        self._pastas = pastas

    def varrer(self, caminho, cancelado=None, progresso=None):
        caminho = caminho.strip("/")
        if caminho not in self._pastas:
            raise RuntimeError(f"Pasta não encontrada no OneDrive: /{caminho}")
        return self._pastas[caminho]


def test_envio_varias_pastas(tmp_path):
    a, b = tmp_path / "Ap Maquinas", tmp_path / "Odorizzi"
    _criar(a, "2024/n1.xml", b"aa")
    _criar(a, "2024/n2.xml", b"bb")
    _criar(b, "2023/n3.xml", b"cc")
    nuvem = _NuvemFalsa({
        "Notas 6 Anos/Ap Maquinas": {"2024/n1.xml": {"tamanho": 2, "hash": None}},
    })
    resumo, itens = situacoes.analisar_envio_varias(
        nuvem, [str(a), str(b)], "Notas 6 Anos", conferir_conteudo=False)
    assert resumo["pastas_locais"] == 2
    assert resumo["a_enviar"] == 2
    assert resumo["ja_enviados_e_conferidos"] == 1
    destinos = sorted(i["destino"] for i in itens if i["acao"] == "enviar")
    assert destinos[0] == "onedrive:/Notas 6 Anos/Ap Maquinas/2024/n2.xml"
    assert destinos[1] == "onedrive:/Notas 6 Anos/Odorizzi/2023/n3.xml"
    assert "Ap Maquinas: 1 a enviar" in resumo["por_pasta"]


def test_cancelamento_interrompe_analise(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _criar(a, "x.txt", b"1")
    b.mkdir()

    def cancelar():
        raise situacoes.AnaliseCancelada()

    with pytest.raises(situacoes.AnaliseCancelada):
        situacoes.analisar_comparacao(None, str(a), str(b), cancelado=cancelar)


_XML_NFE = """<?xml version="1.0" encoding="UTF-8"?>
<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe">
  <NFe><infNFe><ide><dhEmi>2023-05-12T10:30:00-03:00</dhEmi></ide></infNFe></NFe>
</nfeProc>"""


def test_data_da_nota_xml(tmp_path):
    p = tmp_path / "nfe.xml"
    p.write_text(_XML_NFE, encoding="utf-8")
    assert situacoes.data_da_nota(p) == (2023, 5)
    sem_data = tmp_path / "outro.xml"
    sem_data.write_text("<a><b>nada</b></a>", encoding="utf-8")
    assert situacoes.data_da_nota(sem_data) is None


def test_notas_conferindo_o_arquivo(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    destino.mkdir()
    # pasta diz 2022/07, emissão interna 05/2023 -> a pasta manda; divergência vira auditoria
    _criar(origem, "2022/07/divergente.xml", _XML_NFE.encode())
    # sem período na pasta, mas a nota revela 05/2023 -> copiar para 2023/05
    _criar(origem, "diversos/resgatada.xml", _XML_NFE.encode())
    # sem período em lugar nenhum -> manual
    _criar(origem, "diversos/misterio.pdf", b"%PDF-1.4 vazio")

    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        conferir_arquivo=True)

    assert resumo["emissao_divergente_copiada_pela_pasta"] == 1
    assert resumo["emissao_lida_dentro_da_nota"] == 2
    assert resumo["a_copiar"] == 2
    assert resumo["sem_periodo_identificado"] == 1
    assert resumo["atencao"] == 0
    por_destino = {i["destino"].replace("\\", "/"): i for i in itens if i["acao"] == "copiar"}
    divergente = next(v for k, v in por_destino.items() if k.endswith("destino/2022/07/divergente.xml"))
    assert "05/2023" in divergente["detalhe"] and "pela pasta" in divergente["detalhe"]
    # "diversos" vem antes do período no caminho -> fica antes do ano/mês
    resgatada = next(v for k, v in por_destino.items()
                     if k.endswith("destino/diversos/2023/05/resgatada.xml"))
    assert "emissão lida na nota" in resgatada["detalhe"]


def test_arquivo_de_apoio_acompanha_a_pasta(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    destino.mkdir()
    # relatório dentro da pasta 2021/03, mas com data interna 05/2023:
    # é apoio -> acompanha a pasta, sem virar divergência
    _criar(origem, "2021/03/Relatorio_Reducao_Z.xml", _XML_NFE.encode())
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        conferir_arquivo=True)
    assert resumo["emissao_divergente_copiada_pela_pasta"] == 0
    assert resumo["arquivos_de_apoio_pela_pasta"] == 1
    assert resumo["a_copiar"] == 1
    item = itens[0]
    assert item["destino"].replace("\\", "/").endswith("destino/2021/03/Relatorio_Reducao_Z.xml")
    assert "acompanha a pasta" in item["detalhe"]


def test_interrompidos_para_retomada(tmp_path):
    import estado as estado_mod
    db = estado_mod.Estado(tmp_path / "e.sqlite3")
    r1 = db.novo_relatorio("notas", {"origem": "x", "_auto": True})
    db.novo_relatorio("envio", {"pasta_local": "y"})
    pend = db.interrompidos_para_retomada()
    assert {s for s, _, _ in pend} == {"notas", "envio"}
    notas = next(p for s, p, e in pend if s == "notas")
    assert notas["_auto"] is True
    db.marcar_interrompidos()
    assert db.interrompidos_para_retomada() == []
    assert db.obter(r1)["status"] == "erro"


def test_notas_cache_evita_reler(tmp_path):
    import estado as estado_mod
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    destino.mkdir()
    _criar(origem, "diversos/nota.xml", _XML_NFE.encode())
    arquivo = origem / "diversos" / "nota.xml"
    tam, mt = arquivo.stat().st_size, int(arquivo.stat().st_mtime)
    cache = estado_mod.CachePeriodos(tmp_path / "cache.sqlite3")
    try:
        r1, _ = situacoes.analisar_notas(None, str(origem), str(destino), anos=6,
                                         hoje=date(2026, 11, 26), conferir_arquivo=True,
                                         cache_periodos=cache)
        assert r1["emissao_lida_dentro_da_nota"] == 1
        # a leitura ficou guardada: a próxima análise responde pelo cache
        assert cache.obter(str(arquivo), tam, mt) == (2023, 5)
        r2, _ = situacoes.analisar_notas(None, str(origem), str(destino), anos=6,
                                         hoje=date(2026, 11, 26), conferir_arquivo=True,
                                         cache_periodos=cache)
        assert r2["emissao_lida_dentro_da_nota"] == 1
    finally:
        cache.fechar()


def test_notas_conferir_arquivo_exige_origem_local():
    with pytest.raises(ValueError, match="ORIGEM local"):
        situacoes.analisar_notas(None, "onedrive:/Notas", "C:\\destino",
                                 conferir_arquivo=True)


def test_nome_repetido_duplicado_e_renomeado(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    destino.mkdir()
    # mesmo destino (2024/03/nota.pdf) a partir de duas grafias de pasta:
    # conteúdo idêntico -> um só é copiado; conteúdo diferente -> ganha " (2)"
    _criar(origem, "2024/03/nota.pdf", b"conteudo igual")
    _criar(origem, "03-2024/nota.pdf", b"conteudo igual")
    _criar(origem, "Marco 2024/nota.pdf", b"conteudo DIFERENTE")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26))
    # nota fiscal não se descarta: as três vão, duas com sufixo
    assert resumo["a_copiar"] == 3
    assert resumo["duplicados_identicos_copiados_com_sufixo"] == 1
    assert resumo["renomeados_por_nome_repetido"] == 1
    assert resumo["atencao"] == 0
    destinos = sorted(i["destino"].replace("\\", "/") for i in itens if i["acao"] == "copiar")
    assert destinos[0].endswith("destino/2024/03/nota (2).pdf")
    assert destinos[1].endswith("destino/2024/03/nota (3).pdf")
    assert destinos[2].endswith("destino/2024/03/nota.pdf")


def test_destino_com_grafia_diferente_nao_recopia(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    _criar(origem, "2024/09/SINTEGRA/LMF_ESP.txt", b"conteudo")
    _criar(destino, "2024/09/Sintegra/LMF_ESP.txt", b"conteudo")  # mesma pasta p/ Windows
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26))
    assert resumo["ja_no_destino"] == 1
    assert resumo["a_copiar"] == 0


def test_notas_subpastas_da_empresa_acompanham(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    # mesma nota (nome igual) na pasta normal e na subpasta Cancelada:
    # as duas vão, cada uma no seu lugar — sem conflito
    _criar(origem, "2024/03/nota.xml", b"normal")
    _criar(origem, "2024/03/Cancelada/nota.xml", b"cancelada")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26))
    assert resumo["a_copiar"] == 2
    assert resumo["atencao"] == 0
    destinos = sorted(i["destino"].replace("\\", "/") for i in itens)
    assert destinos[0].endswith("destino/2024/03/Cancelada/nota.xml")
    assert destinos[1].endswith("destino/2024/03/nota.xml")


def test_notas_conflito_de_nomes(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    _criar(origem, "loja1/2024/03/nota.pdf", b"aaa")
    _criar(origem, "loja2/2024/03/nota.pdf", b"bbbb")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26))
    # loja1/loja2 vêm antes do período: viram prefixo (empresa -> ano -> mês)
    assert resumo["a_copiar"] == 2
    assert resumo["atencao"] == 0
    destinos = sorted(i["destino"].replace("\\", "/") for i in itens)
    assert destinos[0].endswith("destino/loja1/2024/03/nota.pdf")
    assert destinos[1].endswith("destino/loja2/2024/03/nota.pdf")


def test_filtro_por_lista_de_empresas(tmp_path):
    lista = tmp_path / "empresas.txt"
    lista.write_text("# comentário\n21.255.587/0001-50  ALEXANDRE ODORIZZI - ME\n",
                     encoding="utf-8")
    lida = situacoes.carregar_lista_empresas(lista)
    assert lida["documentos"] == {"21255587000150"}
    assert "alexandre odorizzi" in lida["nomes"]
    docs = lida["documentos"]

    origem, destino = tmp_path / "Saida", tmp_path / "destino"
    destino.mkdir()
    # a lista traz a MATRIZ (0001-50); a nota é de uma FILIAL (0002-31):
    # o casamento é pela raiz do CNPJ, então bate
    _criar(origem, "AlexandreOdorizzi/2024/03/ALEXANDRE ODORIZZI FILIAL-21255587000230/n1.xml",
           b"dentro")
    _criar(origem, "OutraEmpresa/2024/03/OUTRA LTDA-99999999000199/n2.xml", b"fora")
    # raiz da lista aparecendo por coincidência numa chave, mas com dígitos
    # verificadores inválidos: NÃO pode casar
    _criar(origem, "Coincidencia/2024/03/42240321255587000299550010000001.xml", b"fora")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        filtro_docs=docs)
    assert resumo["a_copiar"] == 1
    copiados = [i for i in itens if i["acao"] == "copiar"]
    assert "AlexandreOdorizzi" in copiados[0]["destino"]
    assert resumo.get("pastas_ignoradas_pelo_filtro") == 2
    assert "OutraEmpresa" in resumo.get("exemplos_de_pastas_ignoradas", "")


def test_filtro_casa_pelo_nome_da_pasta(tmp_path):
    """Entrada: o CNPJ nos caminhos é do FORNECEDOR — a empresa precisa casar
    pelo nome da pasta contra a razão social da lista."""
    lista = tmp_path / "empresas.txt"
    lista.write_text("29.627.077/0003-30  AZB LOG LOGISTICA LTDA 0003-30\n",
                     encoding="utf-8")
    lida = situacoes.carregar_lista_empresas(lista)
    origem, destino = tmp_path / "Entrada", tmp_path / "destino"
    destino.mkdir()
    # arquivos sem o CNPJ da AZB no caminho (chave traz o CNPJ do fornecedor)
    _criar(origem, "AZB LOG LOGISTICA/2024/05/42240511111111000111550010000001.xml", b"a")
    _criar(origem, "Fora Da Lista/2024/05/42240522222222000122550010000002.xml", b"b")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        filtro_docs=lida["documentos"], filtro_nomes=lida["nomes"])
    assert resumo["a_copiar"] == 1
    assert resumo["pastas_de_empresa_na_lista"] == 1
    copiado = [i for i in itens if i["acao"] == "copiar"][0]
    assert "AZB LOG LOGISTICA" in copiado["destino"]


def test_lista_pastas_estranhas_no_destino(tmp_path):
    lista = tmp_path / "empresas.txt"
    lista.write_text("21.255.587/0001-50  ALEXANDRE ODORIZZI - ME\n", encoding="utf-8")
    lida = situacoes.carregar_lista_empresas(lista)
    origem, destino = tmp_path / "o", tmp_path / "d"
    _criar(origem, "Alexandre Odorizzi/2024/03/n.xml", b"x")
    _criar(destino, "Alexandre Odorizzi/2024/03/n.xml", b"x")
    _criar(destino, "Acacia/2024/03/sobra.xml", b"sobra")   # sobra de rodada antiga
    _criar(destino, "2026/01/sobra2.xml", b"sobra")
    resumo, _ = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        filtro_docs=lida["documentos"], filtro_nomes=lida["nomes"],
        casar_por_cnpj=False)
    aviso = resumo.get("pastas_no_destino_fora_da_lista", "")
    assert "Acacia" in aviso and "2026" in aviso


def test_nome_compacto_casa_abreviacoes_com_ponto():
    nomes = {situacoes._nome_chave("A.P. OXIGENIO COMERCIAL LTDA 0001-56")}
    assert situacoes._nome_bate("Ap Oxigenio", nomes)
    assert not situacoes._nome_bate("Apolo", nomes)


def test_entrada_sem_cnpj_so_casa_pelo_nome(tmp_path):
    """Entrada: a chave carrega o CNPJ do FORNECEDOR — com casar_por_cnpj
    desligado, empresa de fora não entra nem que compre de um cliente."""
    lista = tmp_path / "empresas.txt"
    lista.write_text("21.255.587/0001-50  ALEXANDRE ODORIZZI - ME\n", encoding="utf-8")
    lida = situacoes.carregar_lista_empresas(lista)
    origem, destino = tmp_path / "Entrada", tmp_path / "destino"
    destino.mkdir()
    # Acacia comprou do Odorizzi: a chave na pasta dela tem o CNPJ DELE (válido!)
    _criar(origem, "Acacia/2024/03/42240321255587000150550010000001.xml", b"fora")
    _criar(origem, "Alexandre Odorizzi/2024/03/nota.xml", b"dentro")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        filtro_docs=lida["documentos"], filtro_nomes=lida["nomes"],
        casar_por_cnpj=False)
    assert resumo["a_copiar"] == 1
    assert "Alexandre Odorizzi" in [i for i in itens if i["acao"] == "copiar"][0]["destino"]
    assert "Acacia" in resumo.get("exemplos_de_pastas_ignoradas", "")


def test_lotes_por_empresa(tmp_path):
    origem, destino = tmp_path / "Saida", tmp_path / "destino"
    destino.mkdir()
    _criar(origem, "Empresa A/2024/03/n1.xml", b"a1")
    _criar(origem, "Empresa B/2023/07/n2.xml", b"b1")
    (origem / "solto.txt").write_bytes(b"x")
    emitidos = []
    resumo, restantes = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26),
        emitir=emitidos.extend)
    assert restantes == []
    assert resumo["empresas_processadas"] == 2
    assert resumo["a_copiar"] == 2
    assert resumo["arquivos_na_origem"] == 2
    assert resumo["soltos_na_raiz"] == 1
    destinos = sorted(i["destino"].replace("\\", "/") for i in emitidos
                      if i["acao"] == "copiar")
    assert destinos[0].endswith("destino/Empresa A/2024/03/n1.xml")
    assert destinos[1].endswith("destino/Empresa B/2023/07/n2.xml")


def test_estrutura_empresa_ano_mes_cancelada(tmp_path):
    origem, destino = tmp_path / "origem", tmp_path / "destino"
    destino.mkdir()
    _criar(origem, "Ap Maquinas/2021/04/nota.xml", b"normal")
    _criar(origem, "Ap Maquinas/2021/04/Cancelada/cancelada.xml", b"cancelada")
    resumo, itens = situacoes.analisar_notas(
        None, str(origem), str(destino), anos=6, hoje=date(2026, 11, 26))
    destinos = sorted(i["destino"].replace("\\", "/") for i in itens)
    assert destinos[0].endswith("destino/Ap Maquinas/2021/04/Cancelada/cancelada.xml")
    assert destinos[1].endswith("destino/Ap Maquinas/2021/04/nota.xml")
