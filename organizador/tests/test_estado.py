import estado


def test_reabrir_erros(tmp_path):
    db = estado.Estado(tmp_path / "e.sqlite3")
    rid = db.novo_relatorio("comparacao", {})
    db.concluir_analise(rid, {"a_copiar": 3}, [
        {"acao": "copiar", "origem": "a/1", "destino": "c/1", "tamanho": 1},
        {"acao": "copiar", "origem": "a/2", "destino": "c/2", "tamanho": 1},
        {"acao": "copiar", "origem": "a/3", "destino": "c/3", "tamanho": 1},
    ])
    assert db.aprovar(rid)
    itens = db.obter(rid)["itens"]
    db.atualizar_itens_lote([(itens[0]["id"], "ok", None),
                             (itens[1]["id"], "erro", "WinError 3"),
                             (itens[2]["id"], "erro", "WinError 3")])
    db.concluir_execucao(rid, 2)
    assert db.obter(rid)["status"] == "executado_com_erros"

    # reabre só os erros: voltam a 'planejado', o ok fica intocado
    assert db.reabrir_erros(rid) == 2
    r = db.obter(rid)
    assert r["status"] == "executando"
    assert r["itens_contagens"] == {"ok": 1, "planejado": 2}
    assert all(i["erro"] is None for i in r["itens"] if i["status"] == "planejado")

    # sem erros não há o que repetir (e em andamento também não)
    assert db.reabrir_erros(rid) == 0
    db.concluir_execucao(rid, 0)
    assert db.obter(rid)["status"] == "executado"
    assert db.reabrir_erros(rid) == 0
