#!/usr/bin/env python3
"""Placar da Mesa do Dia (teste para a frente).

1. Anota o top 10 do app ANTES da abertura do pregão seguinte.
2. Depois que esse pregão fecha, confere com candles de 5 minutos o que teria acontecido.

Grava placar.json, que a aba "Placar" do app lê. Um plano anotado nunca é recalculado,
e um dia já conferido nunca é alterado. Roda depois do atualizar_dados.py.
"""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import atualizar_dados as ad
import backtest as bt

PASTA = Path(__file__).parent
ABERTURA = (10, 0)       # horário de Brasília; plano anotado depois disso não vale
MIN_CANDLES = 40         # candles de 5 min para considerar que há o pregão da ação
MAX_INTERVALO = 5        # dias corridos máximos entre a base e o pregão conferido (feriadões)
DIAS_DE_ESPERA = 4       # por quantos dias tenta de novo se faltar o dado de alguma ação
VALIDADE = 55            # o Yahoo só guarda cerca de 60 dias de candles de 5 min


def abertura_de(dia):
    return datetime(dia.year, dia.month, dia.day, *ABERTURA, tzinfo=ad.TZ_BR)


def prazo_para_anotar(base):
    """Abertura do primeiro dia de semana depois do pregão base."""
    d = base + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return abertura_de(d)


def montar_plano(dados):
    """Mesmo top 10 que o app mostra com os parâmetros padrão."""
    linhas = []
    for a in dados["stocks"]:
        sig = bt.analisar_acao(a)
        linhas.append({"t": a["t"], "side": sig["side"], "score": sig["score"], "entry": sig["entry"],
                       "stop": sig["stop"], "t1": sig["t1"], "t2": sig["t2"]})
    linhas.sort(key=lambda x: (-x["score"], x["t"]))
    return [{"rank": i, **x} for i, x in enumerate(linhas[:bt.TOPO], 1)]


def anotar(placar, dados, agora, log):
    base = dados["session_date"]
    if any(d["base"] == base for d in placar["dias"]):
        return False
    if agora >= prazo_para_anotar(date.fromisoformat(base)):
        log(f"Plano do pregão {base} não anotado: o pregão seguinte já pode ter aberto.")
        return False
    ops = montar_plano(dados)
    if not ops:
        return False
    placar["dias"].append({"base": base, "registrado_em": agora.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "pregao": None, "status": "pendente", "ops": ops})
    log(f"Plano anotado: base {base}, {len(ops)} ações.")
    return True


def pregao_completo(d, agora):
    return d < agora.date() or (d == agora.date() and (agora.hour, agora.minute) >= (18, 20))


def conferir_op(op, barras):
    sig = {**op, "sg": 1 if op["side"] == "C" else -1, "com_custo": True}
    res = bt.simular_5min(sig, barras)
    if res is None:
        return {**op, "res": "nao_disparou"}
    return {**op, "res": res["res"], "r": round(res["r"], 4), "r_liq": round(res.get("r_liq", res["r"]), 4)}


def conferir(placar, agora, baixar, pausa, log):
    pendentes = [d for d in placar["dias"] if d["status"] == "pendente"]
    if not pendentes:
        return False
    cache = {}

    def barras_por_dia(simbolo):
        if simbolo not in cache:
            try:
                por_dia = {}
                for b in baixar(simbolo, "60d", "5m"):
                    por_dia.setdefault(b["d"], []).append(b)
                cache[simbolo] = {d: sorted(v, key=lambda x: x["hm"]) for d, v in por_dia.items()}
            except Exception as e:  # noqa: BLE001
                log(f"5 min {simbolo}: {e}")
                cache[simbolo] = {}
            time.sleep(pausa)
        return cache[simbolo]

    calendario = sorted(barras_por_dia(ad.IBOV))
    if not calendario:
        raise RuntimeError("sem candles de 5 min do Ibovespa; o placar fica como estava")

    mudou = False
    for dia in pendentes:
        base = date.fromisoformat(dia["base"])
        if (agora.date() - base).days > VALIDADE:
            dia.update(status="invalido", motivo="passou do prazo sem dados para conferir")
            mudou = True
            continue
        depois = [d for d in calendario if d > dia["base"]]
        if not depois:
            continue
        pregao = date.fromisoformat(depois[0])
        if not pregao_completo(pregao, agora):
            continue
        registrado = datetime.fromisoformat(dia["registrado_em"].replace("Z", "+00:00"))
        if (pregao - base).days > MAX_INTERVALO:
            dia.update(status="invalido", motivo="falta o pregão seguinte nos dados")
            mudou = True
            continue
        if registrado >= abertura_de(pregao):
            dia.update(status="invalido", motivo="plano anotado depois da abertura")
            mudou = True
            continue
        ops, faltam = [], []
        for op in dia["ops"]:
            barras = barras_por_dia(op["t"] + ".SA").get(depois[0], [])
            if len(barras) < MIN_CANDLES:
                faltam.append(op["t"])
                ops.append({**op, "res": "sem_dados"})
            else:
                ops.append(conferir_op(op, barras))
        if faltam and (agora.date() - pregao).days < DIAS_DE_ESPERA:
            log(f"Pregão {depois[0]}: sem dados de {', '.join(faltam)}; tento de novo depois.")
            continue
        status = "invalido" if len(faltam) == len(ops) else "avaliado"
        dia.update(pregao=depois[0], status=status, ops=ops)
        if status == "invalido":
            dia["motivo"] = "nenhuma ação com dados"
        log(f"Pregão {depois[0]} conferido ({len(ops) - len(faltam)} de {len(ops)} ações com dados).")
        mudou = True
    return mudou


def main(agora=None, baixar=None, pausa=0.4, pasta=PASTA, log=print):
    agora = agora or datetime.now(ad.TZ_BR)
    baixar = baixar or bt.baixar_yf
    arquivo = pasta / "placar.json"
    if arquivo.exists():
        # se o arquivo estiver corrompido, para com erro em vez de apagar o histórico
        placar = json.loads(arquivo.read_text(encoding="utf-8"))
    else:
        placar = {"versao": 1, "parametros": bt.PARAMS_ACAO, "taxa": bt.TAXA, "tick": bt.TICK, "dias": []}
    dados = json.loads((pasta / "data.json").read_text(encoding="utf-8"))

    def salvar():
        placar["atualizado_em"] = agora.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tmp = arquivo.with_suffix(".tmp")
        tmp.write_text(json.dumps(placar, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, arquivo)

    # anota primeiro: assim o plano é salvo mesmo que o download da conferência falhe
    if anotar(placar, dados, agora, log):
        salvar()
    try:
        if conferir(placar, agora, baixar, pausa, log):
            salvar()
    except Exception as e:  # noqa: BLE001
        print("Não consegui conferir o placar:", e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
