#!/usr/bin/env python3
"""Resumen semanal por mail de las variables del dashboard.

Lee los JSON de data/historia/ (los mismos que usa el dashboard), calcula los movimientos
de la semana anterior (lunes a domingo) y arma un mail HTML + texto plano.

Reglas (las mismas del repo): no se inventa nada. La variación semanal compara el último
cierre disponible de la semana contra el último cierre disponible de la semana previa.
Si una serie no tiene datos en la semana, aparece como "sin datos nuevos" con la fecha de
su último dato; nunca se arrastra el valor anterior como si fuera de la semana.

Uso:
  python3 scripts/resumen_semanal.py                  # semana anterior a hoy (hora Chile)
  python3 scripts/resumen_semanal.py --hasta 2026-11-29   # semana que termina ese domingo
  python3 scripts/resumen_semanal.py --salida resumen.html  # guarda el HTML (vista previa)
  python3 scripts/resumen_semanal.py --enviar         # además lo envía por SMTP

El envío usa variables de entorno (secretos de GitHub Actions):
  SMTP_HOST (por defecto smtp.gmail.com), SMTP_PORT (465), SMTP_USER, SMTP_PASSWORD,
  MAIL_DESTINATARIOS (separados por coma). Sin MAIL_DESTINATARIOS no se envía nada.
"""
import argparse
import datetime as dt
import html
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

RAIZ = Path(__file__).resolve().parent.parent
HISTORIA = RAIZ / "data" / "historia"
TZ = ZoneInfo("America/Santiago")

# Orden y grupos del mail. Un id que no exista en data/historia/ se informa como faltante.
GRUPOS = [
    ("Granos", ["maiz_us", "trigo_us", "soya_us", "avena_us"]),
    ("Derivados de soya y DDGS", ["harina_soya_us", "aceite_soya_us", "ddgs_fob_gulf"]),
    ("Azúcar y energía", ["azucar_mundial", "azucar_londres", "petroleo_brent"]),
    ("Monedas", ["usdclp", "usdbrl", "usdpen", "dxy"]),
]
# Series semanales: se compara el último dato contra el dato anterior, aunque sea de otra semana.
SEMANALES = {"ddgs_fob_gulf"}
# Una variación semanal mayor a esto (en %, valor absoluto) se destaca en el mail.
UMBRAL_DESTACADO = 3.0
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def fmt_fecha(f):
    d = dt.date.fromisoformat(f) if isinstance(f, str) else f
    return f"{d.day:02d}-{MESES[d.month - 1]}-{d.year}"


def fmt_num(x, dec):
    s = f"{x:,.{dec}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")  # formato chileno


def fmt_pct(p):
    if p is None:
        return "—"
    signo = "+" if p > 0 else ""
    return f"{signo}{fmt_num(p, 1)}%"


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a / b - 1) * 100


def ultimo_hasta(serie, fecha):
    """Último punto con fecha <= `fecha` (serie ordenada ascendente)."""
    previo = None
    for p in serie:
        if p["fecha"] <= fecha:
            previo = p
        else:
            break
    return previo


def analizar(d, ini, fin):
    """Calcula las métricas de una variable para la semana [ini, fin] (fechas ISO)."""
    serie = [p for p in d.get("serie", []) if isinstance(p.get("close"), (int, float))]
    r = {"id": d["id"], "nombre": d.get("nombre", d["id"]), "unidad": d.get("unidad", ""),
         "dec": d.get("dec", 2), "estado": "ok"}
    if not serie:
        r["estado"] = "vacia"
        return r
    r["ultima_fecha"] = serie[-1]["fecha"]

    if d["id"] in SEMANALES:
        en_semana = [p for p in serie if ini <= p["fecha"] <= fin]
        actual = ultimo_hasta(serie, fin)
        if not en_semana:
            r["estado"] = "sin_datos"
            r["ref"] = actual
            return r
        idx = serie.index(actual)
        anterior = serie[idx - 1] if idx > 0 else None
        r.update(cierre=actual, anterior=anterior,
                 var=pct(actual["close"], anterior and anterior["close"]))
        r["var_abs"] = actual["close"] - anterior["close"] if anterior else None
        hace4 = ultimo_hasta(serie, (dt.date.fromisoformat(actual["fecha"]) - dt.timedelta(days=28)).isoformat())
        r["var4"] = pct(actual["close"], hace4 and hace4["close"])
        return r

    # Solo días hábiles: Yahoo a veces deja una vela de sábado/domingo en monedas (con
    # high = low = close, el último precio del viernes), que no es un cierre de mercado.
    serie = [p for p in serie if dt.date.fromisoformat(p["fecha"]).weekday() < 5]
    semana = [p for p in serie if ini <= p["fecha"] <= fin]
    anterior = ultimo_hasta(serie, (dt.date.fromisoformat(ini) - dt.timedelta(days=1)).isoformat())
    if not semana:
        r["estado"] = "sin_datos"
        r["ref"] = serie[-1] if serie[-1]["fecha"] < ini else anterior
        return r
    cierre = semana[-1]
    r.update(cierre=cierre, anterior=anterior, dias=len(semana),
             var=pct(cierre["close"], anterior and anterior["close"]))
    r["var_abs"] = cierre["close"] - anterior["close"] if anterior else None
    # Trayectoria en base 0 para el gráfico: % acumulado de cada día contra el cierre previo.
    if anterior:
        r["camino"] = [(anterior["fecha"], 0.0)] + [(p["fecha"], pct(p["close"], anterior["close"])) for p in semana]
    highs = [p["high"] for p in semana if isinstance(p.get("high"), (int, float))]
    lows = [p["low"] for p in semana if isinstance(p.get("low"), (int, float))]
    r["max"] = max(highs) if len(highs) == len(semana) else None
    r["min"] = min(lows) if len(lows) == len(semana) else None
    hace4 = ultimo_hasta(serie, (dt.date.fromisoformat(fin) - dt.timedelta(days=28)).isoformat())
    r["var4"] = pct(cierre["close"], hace4 and hace4["close"])
    # Posición frente al último año (52 semanas), con cierres.
    desde = (dt.date.fromisoformat(fin) - dt.timedelta(days=365)).isoformat()
    anio = [p["close"] for p in serie if desde <= p["fecha"] <= fin]
    if len(anio) > 150:  # solo si hay casi un año completo de datos
        if cierre["close"] >= max(anio):
            r["marca52"] = "máximo de 52 semanas"
        elif cierre["close"] <= min(anio):
            r["marca52"] = "mínimo de 52 semanas"
    return r


def cargar(ids):
    datos, faltan = {}, []
    for i in ids:
        f = HISTORIA / f"{i}.json"
        try:
            datos[i] = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            faltan.append(f"{i} ({e.__class__.__name__})")
    return datos, faltan


def semana_anterior(hoy):
    """Lunes y domingo de la semana anterior a `hoy`."""
    lunes_actual = hoy - dt.timedelta(days=hoy.weekday())
    ini = lunes_actual - dt.timedelta(days=7)
    return ini, ini + dt.timedelta(days=6)


VENTANA_CORR = 42   # correlación móvil a 2 meses (~42 días hábiles de retornos diarios)
MIN_CORR = 30       # mínimo de retornos en común dentro de la ventana para calcularla
MIN_DIAS_SEMANA = 3 # mínimo de días de la semana con correlación para promediar
TOP_CORR = 5


def _pearson(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx == 0 or vy == 0:
        return None
    return cov / (vx * vy) ** 0.5


def _promedio_movil(fechas_r, ra, rb, ini, fin):
    """Promedio de la correlación móvil (ventana VENTANA_CORR) en los días hábiles de [ini, fin]."""
    valores = []
    for k, f in enumerate(fechas_r):
        if not (ini <= f <= fin):
            continue
        desde = max(0, k + 1 - VENTANA_CORR)
        if k + 1 - desde < MIN_CORR:
            continue
        r = _pearson(ra[desde:k + 1], rb[desde:k + 1])
        if r is not None:
            valores.append(r)
    if len(valores) < MIN_DIAS_SEMANA:
        return None, len(valores)
    return sum(valores) / len(valores), len(valores)


def correlaciones(datos, ini, fin):
    """Ranking de pares por el PROMEDIO SEMANAL de su correlación móvil a 2 meses.

    Para cada día hábil de la semana se calcula la correlación (Pearson) de los retornos
    diarios de los últimos VENTANA_CORR días; luego se promedian los valores de la semana y
    se ordena de mayor a menor. También se calcula el mismo promedio para la semana anterior,
    para mostrar el cambio. Solo series diarias y días hábiles; el retorno de un par se calcula
    entre fechas en que ambas tienen cierre (no se rellena ningún día faltante)."""
    ini_ant = (dt.date.fromisoformat(ini) - dt.timedelta(days=7)).isoformat()
    fin_ant = (dt.date.fromisoformat(fin) - dt.timedelta(days=7)).isoformat()
    cierres = {}
    for i, d in datos.items():
        if i in SEMANALES:
            continue
        c = {p["fecha"]: p["close"] for p in d.get("serie", [])
             if isinstance(p.get("close"), (int, float)) and p["close"] > 0 and p["fecha"] <= fin
             and dt.date.fromisoformat(p["fecha"]).weekday() < 5}
        if c:
            cierres[i] = c
    ids = list(cierres)
    pares = []
    for a_i, a in enumerate(ids):
        for b in ids[a_i + 1:]:
            # Basta con las fechas comunes de los últimos ~4 meses.
            comunes = sorted(set(cierres[a]) & set(cierres[b]))[-(VENTANA_CORR + 15):]
            if len(comunes) < MIN_CORR + 1:
                continue
            fechas_r = comunes[1:]
            ra = [cierres[a][comunes[k]] / cierres[a][comunes[k - 1]] - 1 for k in range(1, len(comunes))]
            rb = [cierres[b][comunes[k]] / cierres[b][comunes[k - 1]] - 1 for k in range(1, len(comunes))]
            prom, dias = _promedio_movil(fechas_r, ra, rb, ini, fin)
            if prom is None:
                continue  # sin datos suficientes en la semana (p. ej. serie de carga manual vieja)
            prom_ant, _ = _promedio_movil(fechas_r, ra, rb, ini_ant, fin_ant)
            pares.append({"a": datos[a].get("nombre", a), "b": datos[b].get("nombre", b),
                          "r": prom, "r_ant": prom_ant, "dias": dias})
    return sorted(pares, key=lambda x: x["r"], reverse=True)[:TOP_CORR]


def construir(ini, fin):
    ids = [i for _, g in GRUPOS for i in g]
    datos, faltan = cargar(ids)
    res = {i: analizar(datos[i], ini.isoformat(), fin.isoformat()) for i in datos}

    con_var = [r for r in res.values() if r["estado"] == "ok" and r.get("var") is not None]
    ranking = sorted(con_var, key=lambda r: abs(r["var"]), reverse=True)
    destacados = ranking[:3]
    corr = correlaciones(datos, ini.isoformat(), fin.isoformat())
    avisos = [f"No se pudo leer {f}." for f in faltan]
    for r in res.values():
        if r["estado"] == "sin_datos":
            ref = r.get("ref")
            cola = f" (último dato: {fmt_fecha(r['ultima_fecha'])})" if r.get("ultima_fecha") else ""
            avisos.append(f"{r['nombre']}: sin datos en la semana{cola}.")
        elif r["estado"] == "vacia":
            avisos.append(f"{r['nombre']}: la serie está vacía.")
        elif r["estado"] == "ok" and r.get("anterior") is None:
            avisos.append(f"{r['nombre']}: no hay cierre previo para calcular la variación.")

    asunto = f"Resumen semanal agro: {fmt_fecha(ini)} al {fmt_fecha(fin)}"
    return asunto, res, destacados, avisos, ranking, corr


def cambio_corr(c, corto=False):
    if c.get("r_ant") is None:
        return "—" if corto else "sin dato semana anterior"
    d = c["r"] - c["r_ant"]
    return f"{'+' if d > 0 else ''}{fmt_num(d, 2)}" + ("" if corto else " vs sem. anterior")


def frase(r):
    v = r["var"]
    verbo = "subió" if v > 0 else "bajó" if v < 0 else "no cambió"
    t = f"{r['nombre']} {verbo} {fmt_pct(abs(v)).lstrip('+')}" if v else f"{r['nombre']} no cambió"
    t += f" a {fmt_num(r['cierre']['close'], r['dec'])} {r['unidad']}"
    if r.get("marca52"):
        t += f", {r['marca52']}"
    return t + "."


DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def graficar(res, ruta):
    """Gráfico en base 0: un panel por grupo, % acumulado diario desde el cierre de la semana previa.

    Solo dibuja días con dato (los días sin cierre quedan sin punto; no se interpola: la línea
    une los puntos existentes y cada punto real lleva marcador). Devuelve True si lo generó."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.ticker import FuncFormatter
    except ImportError:
        print("matplotlib no está instalado: el mail va sin gráfico.")
        return False
    grupos = [(g, [res[i] for i in ids if i in res and res[i].get("camino") and i not in SEMANALES])
              for g, ids in GRUPOS]
    grupos = [(g, rs) for g, rs in grupos if rs]
    if not grupos:
        return False
    fechas = sorted({f for _, rs in grupos for r in rs for f, _ in r["camino"]})
    pos = {f: k for k, f in enumerate(fechas)}
    etiquetas = [f"{DIAS[dt.date.fromisoformat(f).weekday()]} {dt.date.fromisoformat(f).day}" for f in fechas]
    filas = (len(grupos) + 1) // 2
    fig, ejes = plt.subplots(filas, 2, figsize=(10, 3.6 * filas), dpi=110, squeeze=False)
    colores = ["#1f6feb", "#d1242f", "#1a7f37", "#bf8700", "#8250df"]
    for k, (g, rs) in enumerate(grupos):
        ax = ejes[k // 2][k % 2]
        ax.axhline(0, color="#999", lw=1)
        for c, r in enumerate(rs):
            xs = [pos[f] for f, _ in r["camino"]]
            ys = [v for _, v in r["camino"]]
            ax.plot(xs, ys, marker="o", ms=3.5, lw=1.8, color=colores[c % len(colores)],
                    label=f"{r['nombre']} ({fmt_pct(ys[-1])})")
        ax.set_title(g, fontsize=11, loc="left", fontweight="bold")
        ax.set_xticks(range(len(fechas)))
        ax.set_xticklabels(etiquetas, fontsize=8)
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:+.0f}%".replace("+0%", "0%")))
        ax.tick_params(axis="y", labelsize=8)
        ax.grid(axis="y", color="#eee")
        for lado in ("top", "right"):
            ax.spines[lado].set_visible(False)
        ax.legend(fontsize=7.5, frameon=False, loc="best")
    if len(grupos) % 2:
        ejes[-1][-1].axis("off")
    fig.tight_layout()
    fig.savefig(ruta)
    plt.close(fig)
    return True


def html_mail(asunto, ini, fin, res, destacados, avisos, ranking, corr, img_src=None):
    e = html.escape
    color = lambda v: "#1a7f37" if v and v > 0 else "#c62828" if v and v < 0 else "#555"
    filas = []
    for grupo, ids in GRUPOS:
        filas.append(f'<tr><td colspan="6" style="padding:14px 8px 4px;font-weight:bold;'
                     f'color:#333;border-bottom:2px solid #ddd">{e(grupo)}</td></tr>')
        for i in ids:
            r = res.get(i)
            if r is None:
                continue
            nom = f'{e(r["nombre"])}<br><span style="color:#888;font-size:12px">{e(r["unidad"])}</span>'
            if r["estado"] != "ok":
                ult = fmt_fecha(r["ultima_fecha"]) if r.get("ultima_fecha") else "—"
                filas.append(f'<tr><td style="padding:6px 8px">{nom}</td><td colspan="5" '
                             f'style="padding:6px 8px;color:#999">sin datos nuevos (último: {ult})</td></tr>')
                continue
            dec = r["dec"]
            cierre = fmt_num(r["cierre"]["close"], dec)
            fecha_c = fmt_fecha(r["cierre"]["fecha"])
            v = r.get("var")
            negrita = "font-weight:bold;" if v is not None and abs(v) >= UMBRAL_DESTACADO else ""
            if i in SEMANALES:
                rango = "dato semanal"
            elif r.get("min") is not None:
                rango = f'{fmt_num(r["min"], dec)} – {fmt_num(r["max"], dec)}'
            else:
                rango = "—"
            marca = f'<br><span style="color:#b26a00;font-size:12px">{e(r["marca52"])}</span>' if r.get("marca52") else ""
            filas.append(
                f'<tr><td style="padding:6px 8px;border-bottom:1px solid #eee">{nom}</td>'
                f'<td style="padding:6px 8px;border-bottom:1px solid #eee;text-align:right">{cierre}'
                f'<br><span style="color:#888;font-size:12px">{fecha_c}</span></td>'
                f'<td style="padding:6px 8px;border-bottom:1px solid #eee;text-align:right;{negrita}'
                f'color:{color(v)}">{fmt_pct(v)}{marca}</td>'
                f'<td style="padding:6px 8px;border-bottom:1px solid #eee;text-align:right;color:{color(r.get("var4"))}">'
                f'{fmt_pct(r.get("var4"))}</td>'
                f'<td style="padding:6px 8px;border-bottom:1px solid #eee;text-align:right;color:#555">{rango}</td></tr>')
    top = "".join(f"<li style='margin:4px 0'>{e(frase(r))}</li>" for r in destacados)
    td = 'style="padding:4px 8px;border-bottom:1px solid #eee'
    rk = "".join(
        f'<tr><td {td};color:#888">{n}</td><td {td}">{e(r["nombre"])}</td>'
        f'<td {td};text-align:right;color:{color(r["var"])}">{fmt_pct(r["var"])}</td></tr>'
        for n, r in enumerate(ranking, 1))
    cr = "".join(
        f'<tr><td {td};color:#888">{n}</td><td {td}">{e(c["a"])} y {e(c["b"])}</td>'
        f'<td {td};text-align:right;color:{color(c["r"])}">{fmt_num(c["r"], 2)}'
        f'<br><span style="color:#888;font-size:11px;white-space:nowrap">{cambio_corr(c, corto=True)}</span></td></tr>'
        for n, c in enumerate(corr, 1))
    rankings = f"""<table style="width:100%;margin-top:20px"><tr>
<td style="vertical-align:top;width:50%;padding-right:8px">
<h3 style="font-size:15px;margin:0 0 6px">Ranking: mayor variación de la semana</h3>
<table style="width:100%;border-collapse:collapse;font-size:13px">{rk or "<tr><td>Sin datos.</td></tr>"}</table></td>
<td style="vertical-align:top;width:50%;padding-left:8px">
<h3 style="font-size:15px;margin:0 0 6px">Ranking: mayor correlación móvil</h3>
<table style="width:100%;border-collapse:collapse;font-size:13px">{cr or "<tr><td>Sin datos suficientes.</td></tr>"}</table>
<div style="color:#999;font-size:11px;margin-top:4px">Promedio de la semana de la correlación móvil a 2 meses
({VENTANA_CORR} días hábiles) de los retornos diarios, calculada cada día. 1 = se mueven igual, −1 = en sentido
opuesto. Debajo, el cambio contra el promedio de la semana anterior.</div></td>
</tr></table>"""
    grafico = ""
    if img_src:
        grafico = (f'<h3 style="font-size:15px;margin:24px 0 4px">Evolución de la semana en base 0</h3>'
                   f'<div style="color:#999;font-size:11px;margin-bottom:6px">Variación acumulada de cada día '
                   f'contra el último cierre de la semana anterior (= 0%). Sin DDGS (semanal) ni series sin datos.</div>'
                   f'<img src="{img_src}" alt="Gráfico de la semana en base 0" style="width:100%;max-width:680px">')
    av = ""
    if avisos:
        av = ("<h3 style='font-size:15px;margin:24px 0 6px'>Avisos de datos</h3><ul style='color:#666;font-size:13px'>"
              + "".join(f"<li>{e(a)}</li>" for a in avisos) + "</ul>")
    return f"""<!doctype html><html><body style="margin:0;background:#f5f5f5">
<div style="max-width:680px;margin:0 auto;background:#fff;padding:20px;font-family:Arial,Helvetica,sans-serif;color:#222">
<h2 style="margin:0 0 4px;font-size:20px">Resumen semanal de commodities y tipo de cambio</h2>
<div style="color:#666;font-size:14px">Semana del {fmt_fecha(ini)} al {fmt_fecha(fin)}</div>
<h3 style="font-size:15px;margin:20px 0 6px">Lo más destacado</h3>
<ul style="padding-left:20px;margin:0">{top or "<li>No hubo variaciones que comparar.</li>"}</ul>
{rankings}
{grafico}
<h3 style="font-size:15px;margin:24px 0 0">Desglose completo</h3>
<table style="width:100%;border-collapse:collapse;font-size:14px;margin-top:8px">
<tr style="color:#666;font-size:12px;text-align:right">
<th style="text-align:left;padding:4px 8px">Variable</th><th style="padding:4px 8px">Cierre</th>
<th style="padding:4px 8px">Var. semana</th><th style="padding:4px 8px">Var. 4 sem.</th>
<th style="padding:4px 8px">Rango semana (mín – máx)</th></tr>
{"".join(filas)}
</table>
{av}
<p style="color:#999;font-size:12px;margin-top:24px">Var. semana: último cierre de la semana contra el último
cierre de la semana anterior (DDGS: contra el reporte semanal previo). En negrita, movimientos de {fmt_num(UMBRAL_DESTACADO, 0)}% o más.
Fuentes: Yahoo Finance (futuros y monedas), USGC/World Perspectives (DDGS), Investing (azúcar Nº5 Londres, carga manual).
Datos tomados de los mismos archivos que usa el dashboard; no se rellenan datos faltantes.</p>
</div></body></html>"""


def texto_mail(ini, fin, res, destacados, avisos, ranking, corr):
    l = [f"Resumen semanal: {fmt_fecha(ini)} al {fmt_fecha(fin)}", "", "Lo más destacado:"]
    l += [f"- {frase(r)}" for r in destacados] or ["- No hubo variaciones que comparar."]
    l += ["", "Ranking por mayor variación de la semana:"]
    l += [f"  {n}. {r['nombre']}: {fmt_pct(r['var'])}" for n, r in enumerate(ranking, 1)]
    l += ["", f"Ranking por mayor correlación móvil a 2 meses ({VENTANA_CORR} días hábiles), promedio de la semana:"]
    l += [f"  {n}. {c['a']} y {c['b']}: {fmt_num(c['r'], 2)} ({cambio_corr(c)})" for n, c in enumerate(corr, 1)]
    l += ["", "DESGLOSE COMPLETO"]
    for grupo, ids in GRUPOS:
        l += ["", grupo.upper()]
        for i in ids:
            r = res.get(i)
            if r is None:
                continue
            if r["estado"] != "ok":
                l.append(f"  {r['nombre']}: sin datos nuevos")
                continue
            l.append(f"  {r['nombre']}: {fmt_num(r['cierre']['close'], r['dec'])} {r['unidad']} "
                     f"({fmt_pct(r.get('var'))} semana, {fmt_pct(r.get('var4'))} 4 sem.)")
    if avisos:
        l += ["", "Avisos de datos:"] + [f"- {a}" for a in avisos]
    return "\n".join(l)


def enviar(asunto, cuerpo_html, cuerpo_txt, grafico=None):
    destinatarios = [x.strip() for x in os.environ.get("MAIL_DESTINATARIOS", "").split(",") if x.strip()]
    if not destinatarios:
        print("MAIL_DESTINATARIOS no está configurado: no se envía nada.")
        return
    usuario, clave = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    if not usuario or not clave:
        sys.exit("Faltan SMTP_USER o SMTP_PASSWORD: no se puede enviar.")
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    puerto = int(os.environ.get("SMTP_PORT", "465"))
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = asunto, usuario, ", ".join(destinatarios)
    msg.set_content(cuerpo_txt)
    msg.add_alternative(cuerpo_html, subtype="html")
    if grafico:
        msg.get_payload()[1].add_related(Path(grafico).read_bytes(), "image", "png", cid="<att0>")
    with smtplib.SMTP_SSL(host, puerto, context=ssl.create_default_context()) as s:
        s.login(usuario, clave)
        s.send_message(msg)
    print(f"Enviado a {len(destinatarios)} destinatario(s).")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hasta", help="domingo (AAAA-MM-DD) en que termina la semana a resumir")
    ap.add_argument("--salida", help="ruta donde guardar el HTML")
    ap.add_argument("--grafico", help="ruta del PNG del gráfico base 0; el HTML de --salida lo cita como cid:att0 "
                    "(adjunto en línea en la posición 0 del mail)")
    ap.add_argument("--vista-previa", help="ruta de un HTML con el gráfico incrustado, para mirarlo en el navegador")
    ap.add_argument("--enviar", action="store_true")
    a = ap.parse_args()
    if a.hasta:
        fin = dt.date.fromisoformat(a.hasta)
        ini = fin - dt.timedelta(days=6)
    else:
        ini, fin = semana_anterior(dt.datetime.now(TZ).date())
    asunto, res, destacados, avisos, ranking, corr = construir(ini, fin)
    hay_grafico = bool(a.grafico) and graficar(res, a.grafico)
    cuerpo_html = html_mail(asunto, ini, fin, res, destacados, avisos, ranking, corr,
                            "cid:att0" if hay_grafico else None)
    cuerpo_txt = texto_mail(ini, fin, res, destacados, avisos, ranking, corr)
    print(asunto + "\n")
    print(cuerpo_txt)
    if a.salida:
        Path(a.salida).write_text(cuerpo_html, encoding="utf-8")
    if a.vista_previa:
        src = None
        if hay_grafico:
            import base64
            src = "data:image/png;base64," + base64.b64encode(Path(a.grafico).read_bytes()).decode()
        Path(a.vista_previa).write_text(
            html_mail(asunto, ini, fin, res, destacados, avisos, ranking, corr, src), encoding="utf-8")
    if a.enviar:
        enviar(asunto, cuerpo_html, cuerpo_txt, a.grafico if hay_grafico else None)


if __name__ == "__main__":
    main()
