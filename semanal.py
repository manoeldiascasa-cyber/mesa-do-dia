#!/usr/bin/env python3
"""Modo semanal da Mesa do Dia (ESTUDO, sem vantagem comprovada).

Regra fixa: entre as ações líquidas acima das médias de 50 e 200 dias, as 10 que mais subiram em
3 meses (63 pregões). Entrada na abertura do 1º pregão da semana; stop e alvo a 2 ATR da entrada;
sem tocar em nenhum, sai no fechamento do último pregão. Stop vale antes do alvo no mesmo dia.

O plano é anotado entre sexta 18h20 e segunda 10h e conferido depois que a semana termina.
Grava semanal.json, que a aba "Semanal" do app lê.
"""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import atualizar_dados as ad
import backtest as bt
import placar as pl

PASTA = Path(__file__).parent
TOPO = 10
ATRS = 2                 # distância do stop e do alvo, em ATR
JANELA = 63              # pregões usados para medir a alta
HISTORICO = 200          # pregões necessários para a média longa
DIAS_DE_ESPERA = 4
VALIDADE = 400           # dias; depois disso uma semana sem dados é descartada


def fechou(dia, agora):
    """True se o pregão desse dia já terminou."""
    return agora >= datetime(dia.year, dia.month, dia.day, 18, 20, tzinfo=ad.TZ_BR)


def semana_para_anotar(agora):
    """Segunda-feira da semana cujo plano pode ser anotado agora, ou None."""
    hoje = agora.date()
    segunda = hoje + timedelta(days=(7 - hoje.weekday()) % 7)     # hoje, se for segunda
    sexta = segunda - timedelta(days=3)
    return segunda if fechou(sexta, agora) and agora < pl.abertura_de(segunda) else None


def media(v):
    return sum(v) / len(v)


def indicadores(cs):
    """Números da ação no último candle de cs, ou None se faltar histórico."""
    if len(cs) < HISTORICO:
        return None
    c = [x["c"] for x in cs]
    trs = [max(cs[i]["h"] - cs[i]["l"], abs(cs[i]["h"] - c[i - 1]), abs(cs[i]["l"] - c[i - 1]))
           for i in range(len(cs) - 14, len(cs))]
    return {"ref": c[-1], "atr": media(trs), "alta": c[-1] / c[-1 - JANELA] - 1,
            "em_tendencia": c[-1] > media(c[-50:]) and c[-1] > media(c[-200:]),
            "financeiro": media([x["v"] for x in cs[-21:-1]]) * c[-1]}


def montar_plano(historicos, base):
    liquidas, candidatas = [], []
    for t, cs in historicos.items():
        ate = [x for x in cs if x["d"] <= base]
        if not ate or ate[-1]["d"] != base:
            continue
        i = indicadores(ate)
        if not i or i["financeiro"] < ad.MIN_VOLUME_FINANCEIRO or not i["atr"] > 0:
            continue
        liquidas.append({"t": t, "ref": round(i["ref"], 4)})
        if i["em_tendencia"]:
            candidatas.append((t, i))
    candidatas.sort(key=lambda x: (-x[1]["alta"], x[0]))
    ops = [{"rank": n, "t": t, "ref": round(i["ref"], 4), "atr": round(i["atr"], 4),
            "dist": round(ATRS * i["atr"], 4), "alta_pct": round(100 * i["alta"], 1)}
           for n, (t, i) in enumerate(candidatas[:TOPO], 1)]
    return ops, liquidas


def retorno_liquido(entrada, saida):
    return (saida - entrada) / entrada - bt.TAXA - 2 * bt.TICK / entrada


def simular_semana(barras, dist):
    """barras: candles da semana, em ordem. Devolve entrada, saída e resultado."""
    entrada = barras[0]["o"]
    stop, alvo = entrada - dist, entrada + dist
    for n, b in enumerate(barras):
        saida = res = None
        if n and b["o"] <= stop:
            saida, res = b["o"], "stop"        # abriu abaixo do stop
        elif n and b["o"] >= alvo:
            saida, res = b["o"], "alvo"
        elif b["l"] <= stop:
            saida, res = stop, "stop"
        elif b["h"] >= alvo:
            saida, res = alvo, "alvo"
        if res:
            break
    else:
        saida, res = barras[-1]["c"], "fim"
    return {"res": res, "entrada": entrada, "saida": saida, "data_saida": b["d"],
            "ret": retorno_liquido(entrada, saida)}


def mesmo_preco(cs, base, ref):
    """False se a fonte mudou o preço do dia base (desdobramento, grupamento etc.)."""
    atual = next((x["c"] for x in cs if x["d"] == base), None)
    return atual is not None and abs(atual / ref - 1) < 0.05


def main(agora=None, baixar=None, pausa=0.4, pasta=PASTA, log=print):
    agora = agora or datetime.now(ad.TZ_BR)
    baixar = baixar or bt.baixar_yf
    arquivo = pasta / "semanal.json"
    if arquivo.exists():
        # arquivo corrompido: para com erro em vez de apagar o histórico
        dados = json.loads(arquivo.read_text(encoding="utf-8"))
    else:
        dados = {"versao": 1, "atrs": ATRS, "semanas": []}
    cache = {}

    def candles(simbolo):
        if simbolo not in cache:
            try:
                cs = baixar(simbolo, "2y", "1d")
                cache[simbolo] = [x for x in cs if fechou(date.fromisoformat(x["d"]), agora) and x["l"] > 0]
            except Exception as e:  # noqa: BLE001
                log(f"diário {simbolo}: {e}")
                cache[simbolo] = []
            time.sleep(pausa)
        return cache[simbolo]

    def salvar():
        dados["atualizado_em"] = agora.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tmp = arquivo.with_suffix(".tmp")
        tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, arquivo)

    erro = 0
    # ---------------------------------------------------------------- conferir semanas passadas
    for s in [x for x in dados["semanas"] if x["status"] == "pendente"]:
        segunda = date.fromisoformat(s["semana"])
        sexta = segunda + timedelta(days=4)
        if not fechou(sexta, agora):
            continue
        if (agora.date() - sexta).days > VALIDADE:
            s.update(status="invalido", motivo="sem dados para conferir")
            salvar()
            continue
        dias = [x["d"] for x in candles(ad.IBOV) if s["semana"] <= x["d"] <= sexta.isoformat()]
        if not dias:
            log("Sem candles do Ibovespa para a semana; tento de novo depois.")
            erro = 1
            continue
        if agora.date() == sexta and dias[-1] != sexta.isoformat():
            continue                           # o candle de sexta ainda não chegou
        registrado = datetime.fromisoformat(s["registrado_em"].replace("Z", "+00:00"))
        if registrado >= pl.abertura_de(date.fromisoformat(dias[0])):
            s.update(status="invalido", motivo="plano anotado depois da abertura")
            salvar()
            continue

        def resultado(t, ref, dist):
            cs = candles(t + ".SA")
            barras = [x for x in cs if x["d"] in dias]
            if len(barras) != len(dias) or not mesmo_preco(cs, s["base"], ref):
                return None
            return simular_semana(barras, dist)

        ops, faltam = [], []
        for op in s["ops"]:
            r = resultado(op["t"], op["ref"], op["dist"])
            if r is None:
                faltam.append(op["t"])
                ops.append({**op, "res": "sem_dados"})
            else:
                ops.append({**op, **r, "ret": round(r["ret"], 6)})
        if faltam and (agora.date() - sexta).days < DIAS_DE_ESPERA:
            log(f"Semana de {s['semana']}: sem dados de {', '.join(faltam)}; tento de novo depois.")
            continue
        com = [o["ret"] for o in ops if "ret" in o]
        todas = []
        for a in s["universo"]:
            cs = candles(a["t"] + ".SA")
            barras = [x for x in cs if x["d"] in dias]
            if len(barras) == len(dias) and mesmo_preco(cs, s["base"], a["ref"]):
                todas.append(retorno_liquido(barras[0]["o"], barras[-1]["c"]))
        if not com or not todas:
            s.update(status="invalido", motivo="sem dados das ações", ops=ops)
        else:
            # cada ação do plano recebe 1/10 do dinheiro; lugar vazio ou sem dados fica parado
            s.update(status="avaliado", de=dias[0], ate=dias[-1], ops=ops,
                     carteira=round(sum(com) / TOPO, 6), referencia=round(media(todas), 6))
        log(f"Semana de {s['semana']} conferida: {s['status']}.")
        salvar()

    # ---------------------------------------------------------------- anotar o próximo plano
    segunda = semana_para_anotar(agora)
    if segunda and not any(x["semana"] == segunda.isoformat() for x in dados["semanas"]):
        sexta = segunda - timedelta(days=3)
        anteriores = [x["d"] for x in candles(ad.IBOV) if x["d"] < segunda.isoformat()]
        base = anteriores[-1] if anteriores else None
        if not base or (segunda - date.fromisoformat(base)).days > 5:
            log("Plano semanal não anotado: dados atrasados.")
            erro = 1
        elif agora.date() == sexta and base != sexta.isoformat():
            log("Candle de sexta ainda não chegou; o plano fica para a próxima rodada.")
        else:
            historicos = {t: candles(t + ".SA") for t in ad.TICKERS}
            em_dia = sum(1 for cs in historicos.values() if any(x["d"] == base for x in cs))
            if em_dia < len(ad.TICKERS) // 2:
                log(f"Plano semanal não anotado: só {em_dia} ações com dados de {base}.")
                erro = 1
            else:
                ops, liquidas = montar_plano(historicos, base)
                dados["semanas"].append({
                    "semana": segunda.isoformat(), "base": base, "status": "pendente", "ops": ops,
                    "universo": liquidas,
                    "registrado_em": agora.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
                log(f"Plano semanal anotado: semana de {segunda}, {len(ops)} ações.")
                salvar()
    return erro


if __name__ == "__main__":
    sys.exit(main())
