"""Registro local (SQLite) de relatórios, aprovações e execuções.

Ciclo de um relatório:
  analisando -> pendente -> executando -> executado | executado_com_erros
             -> erro                   (falha na análise)
  pendente   -> descartado             (reprovado no painel)
"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path

_ESQUEMA = """
create table if not exists relatorios(
  id integer primary key autoincrement,
  situacao text not null,
  criado_em text not null,
  params text not null,
  resumo text,
  status text not null default 'analisando',
  aprovado_em text,
  executado_em text,
  erro text);
create table if not exists itens(
  id integer primary key autoincrement,
  relatorio_id integer not null references relatorios(id),
  acao text not null,
  origem text,
  destino text,
  tamanho integer,
  detalhe text,
  status text not null default 'planejado',
  erro text);
create index if not exists itens_rel on itens(relatorio_id);
create index if not exists itens_rel_acao on itens(relatorio_id, acao, origem);
create index if not exists itens_rel_status on itens(relatorio_id, status);
"""


def _agora():
    return datetime.now().isoformat(timespec="seconds")


def _preparar(con):
    # WAL: leituras e escritas convivem sem "database is locked"
    con.execute("pragma journal_mode=wal")
    con.execute("pragma busy_timeout=30000")
    return con


class CachePeriodos:
    """Memória das emissões já lidas dentro das notas (arquivo + tamanho +
    data de modificação -> ano/mês). Reanalisar só lê o que é novo ou mudou."""

    def __init__(self, arquivo: Path):
        Path(arquivo).parent.mkdir(parents=True, exist_ok=True)
        self._con = _preparar(sqlite3.connect(str(arquivo), timeout=60, check_same_thread=False))
        self._con.execute(
            "create table if not exists periodos_nota("
            "caminho text primary key, tamanho integer, mtime integer, ano integer, mes integer)")
        self._con.commit()

    def obter(self, caminho, tamanho, mtime):
        r = self._con.execute(
            "select ano, mes from periodos_nota where caminho=? and tamanho=? and mtime=?",
            (caminho, tamanho or 0, mtime or 0)).fetchone()
        if r is None:
            return None
        return (r[0], r[1]) if r[0] else "sem"

    def salvar_lote(self, linhas):
        self._con.executemany(
            "insert or replace into periodos_nota values(?,?,?,?,?)",
            [(c, t or 0, m or 0, a, me) for c, t, m, a, me in linhas])
        self._con.commit()

    def fechar(self):
        self._con.close()


class CacheVereditos:
    """Memória dos vereditos "este documento é da empresa?" por arquivo
    (caminho + tamanho + data de modificação): reanalisar não relê PDFs já
    conferidos."""

    def __init__(self, arquivo: Path):
        Path(arquivo).parent.mkdir(parents=True, exist_ok=True)
        self._con = _preparar(sqlite3.connect(str(arquivo), timeout=60, check_same_thread=False))
        self._con.execute(
            "create table if not exists veredito_empresa("
            "caminho text primary key, tamanho integer, mtime integer, veredito text)")
        self._con.commit()

    def obter(self, caminho, tamanho, mtime):
        r = self._con.execute(
            "select veredito from veredito_empresa where caminho=? and tamanho=? and mtime=?",
            (caminho, tamanho or 0, mtime or 0)).fetchone()
        return r[0] if r else None

    def salvar_lote(self, linhas):
        self._con.executemany(
            "insert or replace into veredito_empresa values(?,?,?,?)",
            [(c, t or 0, m or 0, v) for c, t, m, v in linhas])
        self._con.commit()

    def fechar(self):
        self._con.close()


class Estado:
    def __init__(self, arquivo: Path):
        Path(arquivo).parent.mkdir(parents=True, exist_ok=True)
        self._arquivo = str(arquivo)
        with self._con() as c:
            c.executescript(_ESQUEMA)

    def _con(self):
        c = _preparar(sqlite3.connect(self._arquivo, timeout=30))
        c.row_factory = sqlite3.Row
        return c

    def interrompidos_para_retomada(self):
        """O trabalho mais recente de cada situação que morreu no meio:
        [(situacao, params, estava_executando)] — para relançar na partida."""
        with self._con() as c:
            linhas = c.execute(
                "select situacao, params, status from relatorios "
                "where status in ('analisando','executando') order by id").fetchall()
        ultimos = {}
        for l in linhas:
            ultimos[l["situacao"]] = (json.loads(l["params"]), l["status"] == "executando")
        return [(s, p, e) for s, (p, e) in ultimos.items()]

    def marcar_interrompidos(self):
        """Relatórios que ficaram em analisando/executando de uma execução
        anterior do aplicativo não vão mais andar — marca como erro."""
        with self._con() as c:
            c.execute("update relatorios set status='erro', "
                      "erro='interrompido — o aplicativo foi reiniciado durante a análise/execução' "
                      "where status in ('analisando','executando')")

    def novo_relatorio(self, situacao, params):
        with self._con() as c:
            cur = c.execute(
                "insert into relatorios(situacao, criado_em, params) values(?,?,?)",
                (situacao, _agora(), json.dumps(params, ensure_ascii=False)))
            return cur.lastrowid

    def adicionar_itens(self, rid, itens):
        """Grava itens aos poucos, durante a análise por lotes — a memória
        não precisa segurar milhões de linhas."""
        with self._con() as c:
            c.executemany(
                "insert into itens(relatorio_id, acao, origem, destino, tamanho, detalhe) "
                "values(?,?,?,?,?,?)",
                [(rid, i["acao"], i.get("origem"), i.get("destino"),
                  i.get("tamanho"), i.get("detalhe")) for i in itens])

    def concluir_analise(self, rid, resumo, itens):
        with self._con() as c:
            c.executemany(
                "insert into itens(relatorio_id, acao, origem, destino, tamanho, detalhe) "
                "values(?,?,?,?,?,?)",
                [(rid, i["acao"], i.get("origem"), i.get("destino"),
                  i.get("tamanho"), i.get("detalhe")) for i in itens])
            c.execute("update relatorios set resumo=?, status='pendente' where id=?",
                      (json.dumps(resumo, ensure_ascii=False), rid))

    def falhar(self, rid, erro):
        with self._con() as c:
            c.execute("update relatorios set status='erro', erro=? where id=?", (str(erro)[:2000], rid))

    def aprovar(self, rid):
        with self._con() as c:
            cur = c.execute(
                "update relatorios set status='executando', aprovado_em=? "
                "where id=? and status='pendente'", (_agora(), rid))
            return cur.rowcount == 1

    def cancelar_registro(self, rid):
        with self._con() as c:
            c.execute("update relatorios set status='cancelado' where id=?", (rid,))

    def descartar(self, rid):
        with self._con() as c:
            cur = c.execute(
                "update relatorios set status='descartado' where id=? and status='pendente'", (rid,))
            return cur.rowcount == 1

    def atualizar_itens_lote(self, linhas):
        """[(item_id, status, erro)] numa transação só — a execução registra
        em lotes para não pagar um commit por arquivo."""
        with self._con() as c:
            c.executemany(
                "update itens set status=?, erro=? where id=?",
                [(s, e and str(e)[:2000], i) for i, s, e in linhas])

    def atualizar_item(self, item_id, status, erro=None):
        with self._con() as c:
            c.execute("update itens set status=?, erro=? where id=?",
                      (status, erro and str(erro)[:2000], item_id))

    def reabrir_erros(self, rid):
        """Botão "Repetir apenas os erros": as linhas com erro voltam a
        'planejado' e o relatório volta a executar; o que deu ok não é tocado.
        Devolve quantas linhas foram reabertas."""
        with self._con() as c:
            linha = c.execute("select status from relatorios where id=?", (rid,)).fetchone()
            if not linha or linha["status"] not in ("executado_com_erros", "executado"):
                return 0
            cur = c.execute(
                "update itens set status='planejado', erro=null "
                "where relatorio_id=? and status='erro'", (rid,))
            if cur.rowcount:
                c.execute("update relatorios set status='executando' where id=?", (rid,))
            return cur.rowcount

    def concluir_execucao(self, rid, erros):
        status = "executado_com_erros" if erros else "executado"
        with self._con() as c:
            c.execute("update relatorios set status=?, executado_em=? where id=?",
                      (status, _agora(), rid))

    def excluir(self, rid):
        """Apaga o registro do relatório (histórico apenas; nenhum arquivo é
        tocado). Em andamento não pode: primeiro Parar."""
        with self._con() as c:
            linha = c.execute("select status from relatorios where id=?", (rid,)).fetchone()
            if not linha or linha["status"] in ("analisando", "executando"):
                return False
            c.execute("delete from itens where relatorio_id=?", (rid,))
            c.execute("delete from relatorios where id=?", (rid,))
            return True

    def listar_relatorios(self, limite=50):
        with self._con() as c:
            linhas = c.execute(
                "select id, situacao, criado_em, status, resumo, aprovado_em, executado_em, erro "
                "from relatorios order by id desc limit ?", (limite,)).fetchall()
        saida = []
        for l in linhas:
            d = dict(l)
            d["resumo"] = json.loads(d["resumo"]) if d["resumo"] else None
            saida.append(d)
        return saida

    def obter(self, rid, limite_itens=None):
        """limite_itens: só as primeiras N linhas (o painel usa 200 — abrir um
        relatório de milhões de itens não pode travar o navegador)."""
        with self._con() as c:
            rel = c.execute("select * from relatorios where id=?", (rid,)).fetchone()
            if not rel:
                return None
            sql = ("select * from itens where relatorio_id=? order by "
                   "case status when 'erro' then 0 else 1 end, acao, origem")
            parametros = [rid]
            if limite_itens:
                sql += " limit ?"
                parametros.append(limite_itens)
            itens = c.execute(sql, parametros).fetchall()
            contagens = c.execute(
                "select status, count(*) as n from itens where relatorio_id=? group by status",
                (rid,)).fetchall()
            a_executar = c.execute(
                "select count(*) from itens where relatorio_id=? and status='planejado' "
                "and acao in ('enviar','copiar')", (rid,)).fetchone()[0]
        d = dict(rel)
        d["params"] = json.loads(d["params"])
        d["resumo"] = json.loads(d["resumo"]) if d["resumo"] else None
        d["itens"] = [dict(i) for i in itens]
        d["itens_contagens"] = {l["status"]: l["n"] for l in contagens}
        d["itens_total"] = sum(d["itens_contagens"].values())
        d["a_executar"] = a_executar
        return d
