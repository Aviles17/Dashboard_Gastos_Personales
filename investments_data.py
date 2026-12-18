"""
================================================================================
DATOS DE INVERSIONES
================================================================================
Carga posiciones de renta fija y renta variable desde archivos (CSV) guardados
en un Blob Storage de Azure separado del que usa el dashboard de gastos (o
localmente vía INVESTMENTS_LOCAL_PATH para pruebas), y trae precios en vivo +
tasa USD/COP desde Twelve Data.

FUENTE DE VERDAD DE LA RENTA VARIABLE: el historial de transacciones
(`Transacciones.csv`, export de la hoja "Historial de Transacciones" del libro
Portafolio_Activo.ods). `Portafolio_Activo.csv` es una FOTO del estado actual:
colapsa en una fila una posición que pudo construirse en varias compras a
precios distintos (DCA), y por eso no alcanza para reconstruir el pasado. Del
ledger se derivan, ciclo por ciclo, la cantidad de acciones y el costo base
reales; el snapshot queda para metadatos (nombre) y como control de
reconciliación (ver reconcile_positions).

Esquemas internos (agnósticos de la fuente, para que cambiar de dónde vienen
los datos no obligue a tocar el resto del código):
  - fixed_df:    id_producto, tipo_producto, entidad, capital_invertido, tea,
                 moneda, fecha_apertura, fecha_vencimiento
  - tx_df:       fecha, ciclo, ticker, tipo, componente, cantidad, precio,
                 comision, monto, flujo_efectivo
  - timeline_df: id_posicion, ciclo, cantidad, costo_base, flujo_neto
  - cash_df:     ciclo, efectivo, aportes_netos, dividendos
  - var_pos_df:  id_posicion, ticker, nombre, cantidad, precio_compra,
                 costo_base, precio_actual_csv, moneda, fecha_compra
  - price_df:    id_posicion, ciclo, precio

No depende de Streamlit (funciones puras de pandas + requests), para poder
testearlo sin levantar la app.
================================================================================
"""

import logging

import pandas as pd
import requests

logger = logging.getLogger(__name__)

TWELVE_DATA_BASE_URL = "https://api.twelvedata.com"
TWELVE_DATA_TIMEOUT = 10

# Fallback sin API key para la tasa USD/COP cuando Twelve Data falla o se
# queda sin créditos del minuto (ver fetch_usd_cop_rate_fallback).
FALLBACK_FX_URL = "https://open.er-api.com/v6/latest/USD"
FALLBACK_FX_TIMEOUT = 10


def _log_twelve_data_error(endpoint: str, resp: requests.Response | None, data: dict | None, exc: Exception | None = None):
    if exc is not None:
        logger.warning("Twelve Data [%s]: excepción al llamar/parsear la respuesta: %r", endpoint, exc)
        return
    code = data.get("code") if isinstance(data, dict) else None
    msg = data.get("message") if isinstance(data, dict) else None
    if code == 429:
        logger.warning("Twelve Data [%s]: límite de créditos por minuto excedido (status=%s): %s",
                        endpoint, resp.status_code if resp is not None else "?", msg)
    else:
        logger.warning("Twelve Data [%s]: respuesta inesperada (status=%s, code=%s): %s",
                        endpoint, resp.status_code if resp is not None else "?", code, data)


# ------------------------------------------------------------------------------
# CARGA DESDE CSV (renta fija / renta variable)
# ------------------------------------------------------------------------------
def load_fixed_income(df_raw: pd.DataFrame) -> pd.DataFrame:
    """Normaliza el CSV de renta fija (Portafolio_Fijo.csv) al esquema interno.

    Columnas esperadas del CSV: Producto, Tipo, Entidad,
    Capital Invertido (COP), TEA (%), Moneda, Fecha Apertura,
    Fecha Vencimiento (vacío si no aplica).
    """
    return pd.DataFrame({
        "id_producto": df_raw["Producto"].astype(str),
        "tipo_producto": df_raw["Tipo"].astype(str),
        "entidad": df_raw["Entidad"].astype(str),
        "capital_invertido": pd.to_numeric(df_raw["Capital Invertido (COP)"]),
        "tea": pd.to_numeric(df_raw["TEA (%)"]) / 100.0,
        "moneda": df_raw["Moneda"].astype(str),
        "fecha_apertura": pd.to_datetime(df_raw["Fecha Apertura"]),
        "fecha_vencimiento": pd.to_datetime(df_raw["Fecha Vencimiento"], errors="coerce"),
    })


def load_variable_positions(df_raw: pd.DataFrame) -> pd.DataFrame:
    """Normaliza la FOTO de renta variable (Portafolio_Activo.csv) al esquema
    interno. Es el modo degradado: se usa tal cual solo si no hay ledger de
    transacciones disponible, y en ese caso el histórico es aproximado (asume
    que la cantidad actual se mantuvo constante desde la primera compra).

    `Costo Total (USD)` se lee en vez de recalcular precio × cantidad porque es
    el cost basis del bróker (comisión incluida) y no arrastra el redondeo a 2
    decimales de `Precio Entrada (USD)`. Si la columna no está, se cae a
    precio × cantidad.
    """
    cantidad = pd.to_numeric(df_raw["Cantidad"])
    precio_entrada = pd.to_numeric(df_raw["Precio Entrada (USD)"])
    if "Costo Total (USD)" in df_raw.columns:
        costo_base = pd.to_numeric(df_raw["Costo Total (USD)"])
    else:
        logger.warning("Snapshot: falta la columna 'Costo Total (USD)', "
                       "se usa precio de entrada × cantidad como costo base")
        costo_base = cantidad * precio_entrada

    return pd.DataFrame({
        "id_posicion": df_raw["Ticker"].astype(str),
        "ticker": df_raw["Ticker"].astype(str),
        "nombre": df_raw["Nombre"].astype(str),
        "cantidad": cantidad,
        # costo promedio con comisión incluida: el break-even real
        "precio_compra": costo_base / cantidad,
        "costo_base": costo_base,
        "precio_actual_csv": pd.to_numeric(df_raw["Precio Actual (USD)"]),
        "moneda": "USD",
        "fecha_compra": pd.to_datetime(df_raw["Fecha Entrada"]),
    })


# ------------------------------------------------------------------------------
# LEDGER DE TRANSACCIONES (fuente de verdad de la renta variable)
# ------------------------------------------------------------------------------
TX_COMPRA = "Compra"
TX_VENTA = "Venta"
TX_APORTE = "Aporte"
TX_RETIRO = "Retiro"
TX_DIVIDENDO = "Dividendo"

# El CSV guarda SIEMPRE la magnitud en "Monto Total (USD)" y deja el signo
# implícito en "Tipo" (convención del diccionario de datos del libro
# Portafolio_Activo.ods). Acá se vuelve explícito.
_SIGNO_EFECTIVO = {
    TX_APORTE: +1,
    TX_DIVIDENDO: +1,
    TX_VENTA: +1,
    TX_COMPRA: -1,
    TX_RETIRO: -1,
}


def load_transactions(df_raw: pd.DataFrame) -> pd.DataFrame:
    """Normaliza el historial de transacciones (Transacciones.csv) al esquema
    interno.

    Columnas esperadas: Fecha, Ticker, Tipo, Componente, Cantidad,
    Precio (USD), Comision (USD), Monto Total (USD), Regla Disparada,
    Saldo Efectivo Resultante (USD), Tesis Vinculada, Notas.

    `Ticker` viene vacío en los movimientos que solo mueven efectivo (aportes y
    retiros). El orden del archivo se preserva dentro de un mismo día (sort
    estable), porque en una fecha puede haber una venta que financia una compra
    y el orden importa para la cadena de efectivo.
    """
    faltantes = [c for c in ("Fecha", "Ticker", "Tipo", "Monto Total (USD)")
                 if c not in df_raw.columns]
    if faltantes:
        raise ValueError(f"Transacciones.csv: faltan columnas obligatorias {faltantes}")

    df = pd.DataFrame({
        "fecha": pd.to_datetime(df_raw["Fecha"]),
        "ticker": df_raw["Ticker"].fillna("").astype(str).str.strip(),
        "tipo": df_raw["Tipo"].astype(str).str.strip(),
        "componente": df_raw.get("Componente", pd.Series("", index=df_raw.index)).fillna("").astype(str).str.strip(),
        "cantidad": pd.to_numeric(df_raw.get("Cantidad"), errors="coerce").fillna(0.0),
        "precio": pd.to_numeric(df_raw.get("Precio (USD)"), errors="coerce"),
        "comision": pd.to_numeric(df_raw.get("Comision (USD)"), errors="coerce").fillna(0.0),
        "monto": pd.to_numeric(df_raw["Monto Total (USD)"], errors="coerce").fillna(0.0).abs(),
    })
    df["ciclo"] = df["fecha"].dt.strftime("%Y-%m")
    df["flujo_efectivo"] = df["tipo"].map(_SIGNO_EFECTIVO).fillna(0).astype(float) * df["monto"]

    desconocidos = sorted(set(df["tipo"]) - set(_SIGNO_EFECTIVO))
    if desconocidos:
        logger.warning("Ledger: tipos de transacción no reconocidos, se ignoran "
                       "para el efectivo y la cantidad: %s", desconocidos)

    return df.sort_values("fecha", kind="stable").reset_index(drop=True)


def build_position_timeline(tx_df: pd.DataFrame, ciclos: list[str]) -> pd.DataFrame:
    """Cantidad de acciones y costo base de cada posición al CIERRE de cada
    ciclo, más el capital que entró o salió de esa posición DURANTE el ciclo.

    Es la pieza que arregla el DCA: una posición construida en varias compras
    ya no se proyecta hacia atrás con la cantidad de hoy, sino que crece ciclo
    a ciclo como ocurrió en realidad.

    Costo promedio ponderado (el método que reporta IBKR): una venta retira
    costo base en proporción a las acciones vendidas y el resto del costo queda
    en las acciones que siguen vivas.

    `flujo_neto` es el efectivo neto que la posición absorbió en el ciclo
    (compras − ventas); compute_variable_cycle_returns lo resta para no contar
    capital nuevo como ganancia.
    """
    ciclos_sorted = sorted(ciclos)
    columnas = ["id_posicion", "ciclo", "cantidad", "costo_base", "flujo_neto"]
    if not ciclos_sorted:
        return pd.DataFrame([], columns=columnas)

    operaciones = [t for t in tx_df.sort_values("fecha", kind="stable").itertuples()
                   if t.ticker and t.tipo in (TX_COMPRA, TX_VENTA)]

    rows = []
    estado: dict[str, dict[str, float]] = {}
    idx = 0
    for ciclo in ciclos_sorted:
        flujo_ciclo: dict[str, float] = {}
        # "<=" y no "==" para que una transacción anterior al primer ciclo de la
        # lista igual se aplique (si no, la posición aparecería de la nada).
        # Los ciclos son 'YYYY-MM', así que el orden lexicográfico es el
        # cronológico.
        while idx < len(operaciones) and operaciones[idx].ciclo <= ciclo:
            tx = operaciones[idx]
            idx += 1
            pos = estado.setdefault(tx.ticker, {"cantidad": 0.0, "costo_base": 0.0})
            if tx.tipo == TX_COMPRA:
                pos["cantidad"] += tx.cantidad
                pos["costo_base"] += tx.monto
                flujo_ciclo[tx.ticker] = flujo_ciclo.get(tx.ticker, 0.0) + tx.monto
            else:  # TX_VENTA
                if tx.cantidad > pos["cantidad"] + 1e-9:
                    logger.warning("Ledger: venta de %s acc de %s el %s supera las "
                                   "%s acc en cartera; se vende lo disponible",
                                   tx.cantidad, tx.ticker, tx.fecha.date(), pos["cantidad"])
                vendidas = min(tx.cantidad, pos["cantidad"])
                costo_unitario = pos["costo_base"] / pos["cantidad"] if pos["cantidad"] else 0.0
                pos["cantidad"] -= vendidas
                pos["costo_base"] -= costo_unitario * vendidas
                flujo_ciclo[tx.ticker] = flujo_ciclo.get(tx.ticker, 0.0) - tx.monto

        for ticker, pos in estado.items():
            rows.append({"id_posicion": ticker, "ciclo": ciclo,
                         "cantidad": pos["cantidad"], "costo_base": pos["costo_base"],
                         "flujo_neto": flujo_ciclo.get(ticker, 0.0)})

    if idx < len(operaciones):
        pendientes = sorted({operaciones[i].ciclo for i in range(idx, len(operaciones))})
        logger.warning("Ledger: hay transacciones en ciclos posteriores al último "
                       "ciclo conocido (%s); no se reflejan en el histórico", pendientes)

    return pd.DataFrame(rows, columns=columnas)


def build_snapshot_timeline(var_pos_df: pd.DataFrame, ciclos: list[str]) -> pd.DataFrame:
    """Timeline APROXIMADO a partir de la foto, para cuando no hay ledger.

    Asume que la cantidad de hoy se mantuvo constante desde la primera compra,
    que es justamente lo que el ledger viene a corregir: una posición armada
    por DCA aparecerá más grande de lo que fue en los ciclos viejos. Se
    mantiene solo como modo degradado para que la pestaña no quede vacía si
    falta Transacciones.csv.
    """
    columnas = ["id_posicion", "ciclo", "cantidad", "costo_base", "flujo_neto"]
    rows = []
    for _, pos in var_pos_df.iterrows():
        # El ciclo de la compra cuenta: se compara contra el FIN del ciclo, no
        # contra su inicio, para que una compra a mitad de mes no se pierda.
        activos = [c for c in sorted(ciclos)
                   if pd.Timestamp(c) + pd.DateOffset(months=1) > pos["fecha_compra"]]
        for i, ciclo in enumerate(activos):
            rows.append({"id_posicion": pos["id_posicion"], "ciclo": ciclo,
                         "cantidad": pos["cantidad"], "costo_base": pos["costo_base"],
                         # todo el capital entra en el primer ciclo activo
                         "flujo_neto": pos["costo_base"] if i == 0 else 0.0})
    return pd.DataFrame(rows, columns=columnas)


def build_cash_timeline(tx_df: pd.DataFrame, ciclos: list[str]) -> pd.DataFrame:
    """Efectivo sin desplegar y aportes netos acumulados al cierre de cada
    ciclo, más los dividendos cobrados DURANTE el ciclo.

    El efectivo importa porque un aporte que todavía no se desplegó no es
    ganancia ni pérdida: sin esta serie, el portafolio parece más chico de lo
    que es (o el retorno más grande, si se divide por un capital incompleto).
    """
    ciclos_sorted = sorted(ciclos)
    columnas = ["ciclo", "efectivo", "aportes_netos", "dividendos"]
    if not ciclos_sorted:
        return pd.DataFrame([], columns=columnas)

    operaciones = list(tx_df.sort_values("fecha", kind="stable").itertuples())
    rows = []
    efectivo = 0.0
    aportes_netos = 0.0
    idx = 0
    for ciclo in ciclos_sorted:
        dividendos = 0.0
        while idx < len(operaciones) and operaciones[idx].ciclo <= ciclo:
            tx = operaciones[idx]
            idx += 1
            efectivo += tx.flujo_efectivo
            if tx.tipo == TX_APORTE:
                aportes_netos += tx.monto
            elif tx.tipo == TX_RETIRO:
                aportes_netos -= tx.monto
            elif tx.tipo == TX_DIVIDENDO:
                dividendos += tx.monto
        rows.append({"ciclo": ciclo, "efectivo": efectivo,
                     "aportes_netos": aportes_netos, "dividendos": dividendos})

    return pd.DataFrame(rows, columns=columnas)


def derive_positions_from_ledger(tx_df: pd.DataFrame, snapshot_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """Posiciones vivas reconstruidas desde el ledger, en el esquema interno de
    renta variable. `precio_compra` es el costo promedio ponderado CON comisión
    (el break-even real), no el precio de una sola entrada.

    Del snapshot se toman solo los metadatos que el ledger no trae: el nombre
    del activo y el último precio conocido (respaldo cuando Twelve Data falla).
    Las posiciones liquidadas por completo se excluyen.
    """
    columnas = ["id_posicion", "ticker", "nombre", "cantidad", "precio_compra",
                "costo_base", "precio_actual_csv", "moneda", "fecha_compra"]

    operaciones = tx_df[(tx_df["ticker"] != "") & (tx_df["tipo"].isin([TX_COMPRA, TX_VENTA]))]
    if operaciones.empty:
        return pd.DataFrame([], columns=columnas)

    tickers = list(dict.fromkeys(operaciones["ticker"]))
    # Un solo ciclo final: el estado acumulado de TODAS las transacciones.
    ciclo_final = operaciones["ciclo"].max()
    final = build_position_timeline(operaciones, [ciclo_final]).set_index("id_posicion")

    meta = snapshot_df.set_index("ticker") if snapshot_df is not None and not snapshot_df.empty else None
    rows = []
    for ticker in tickers:
        cantidad = float(final.loc[ticker, "cantidad"])
        if cantidad <= 1e-9:
            continue
        costo_base = float(final.loc[ticker, "costo_base"])
        nombre = ticker
        precio_csv = costo_base / cantidad
        if meta is not None and ticker in meta.index:
            nombre = str(meta.loc[ticker, "nombre"])
            precio_csv = float(meta.loc[ticker, "precio_actual_csv"])
        rows.append({
            "id_posicion": ticker,
            "ticker": ticker,
            "nombre": nombre,
            "cantidad": cantidad,
            "precio_compra": costo_base / cantidad,
            "costo_base": costo_base,
            "precio_actual_csv": precio_csv,
            "moneda": "USD",
            "fecha_compra": operaciones[operaciones["ticker"] == ticker]["fecha"].min(),
        })
    return pd.DataFrame(rows, columns=columnas)


def reconcile_positions(ledger_pos_df: pd.DataFrame, snapshot_df: pd.DataFrame,
                         tol_cantidad: float = 1e-4, tol_costo: float = 0.02) -> pd.DataFrame:
    """Compara las posiciones derivadas del ledger contra la foto de
    Portafolio_Activo.csv y devuelve solo las divergencias.

    Existe porque las dos fuentes se mantienen a mano y pueden desincronizarse
    (justamente el problema que motivó este modelo: un DCA registrado en la
    foto pero no en el historial, o al revés). Devuelve columnas: ticker,
    campo, ledger, snapshot, diferencia.
    """
    columnas = ["ticker", "campo", "ledger", "snapshot", "diferencia"]
    if ledger_pos_df.empty or snapshot_df.empty:
        return pd.DataFrame([], columns=columnas)

    izq = ledger_pos_df.set_index("ticker")
    der = snapshot_df.set_index("ticker")
    filas = []

    for ticker in sorted(set(izq.index) | set(der.index)):
        if ticker not in izq.index:
            filas.append({"ticker": ticker, "campo": "posición",
                          "ledger": "ausente", "snapshot": "presente", "diferencia": "—"})
            continue
        if ticker not in der.index:
            filas.append({"ticker": ticker, "campo": "posición",
                          "ledger": "presente", "snapshot": "ausente", "diferencia": "—"})
            continue
        for campo, tol in (("cantidad", tol_cantidad), ("costo_base", tol_costo)):
            a, b = float(izq.loc[ticker, campo]), float(der.loc[ticker, campo])
            if abs(a - b) > tol:
                filas.append({"ticker": ticker, "campo": campo,
                              "ledger": round(a, 4), "snapshot": round(b, 4),
                              "diferencia": round(a - b, 4)})

    return pd.DataFrame(filas, columns=columnas)


# ------------------------------------------------------------------------------
# TWELVE DATA (precios en vivo + tasa USD/COP)
# ------------------------------------------------------------------------------
def fetch_live_prices(tickers: list[str], api_key: str | None) -> dict[str, float]:
    """Precio actual por ticker. Devuelve {} si no hay API key o falla la
    llamada (el resto del código debe hacer fallback al precio del CSV)."""
    tickers = list(dict.fromkeys(tickers))
    if not api_key:
        logger.warning("Twelve Data [price]: TWELVE_DATA_API_KEY no configurada, se omite la llamada")
        return {}
    if not tickers:
        return {}
    resp = None
    try:
        resp = requests.get(f"{TWELVE_DATA_BASE_URL}/price",
                             params={"symbol": ",".join(tickers), "apikey": api_key},
                             timeout=TWELVE_DATA_TIMEOUT)
        data = resp.json()
    except Exception as e:
        _log_twelve_data_error("price", resp, None, exc=e)
        return {}

    if len(tickers) == 1:
        if "price" in data:
            logger.info("Twelve Data [price]: %s = %s", tickers[0], data["price"])
            return {tickers[0]: float(data["price"])}
        _log_twelve_data_error("price", resp, data)
        return {}

    out = {}
    for t in tickers:
        v = data.get(t)
        if isinstance(v, dict) and "price" in v:
            out[t] = float(v["price"])
        else:
            logger.warning("Twelve Data [price]: sin precio para %s en la respuesta batch: %s", t, v)
    if out:
        logger.info("Twelve Data [price]: precios en vivo obtenidos para %s", list(out.keys()))
    if len(out) < len(tickers) and not out:
        _log_twelve_data_error("price", resp, data)
    return out


def fetch_usd_cop_rate(api_key: str | None) -> float | None:
    """Tasa de cambio USD/COP actual, o None si no hay key o falla la llamada."""
    if not api_key:
        logger.warning("Twelve Data [exchange_rate]: TWELVE_DATA_API_KEY no configurada, se omite la llamada")
        return None
    resp = None
    try:
        resp = requests.get(f"{TWELVE_DATA_BASE_URL}/exchange_rate",
                             params={"symbol": "USD/COP", "apikey": api_key},
                             timeout=TWELVE_DATA_TIMEOUT)
        data = resp.json()
    except Exception as e:
        _log_twelve_data_error("exchange_rate", resp, None, exc=e)
        return None

    if "rate" in data:
        logger.info("Twelve Data [exchange_rate]: USD/COP = %s", data["rate"])
        return float(data["rate"])
    _log_twelve_data_error("exchange_rate", resp, data)
    return None


def fetch_usd_cop_rate_fallback() -> float | None:
    """Fallback sin API key para USD/COP vía open.er-api.com (ExchangeRate-API,
    tier gratuito, sin registro). Se usa cuando Twelve Data falla (créditos
    agotados, sin key, error de red). None si también falla este fallback."""
    resp = None
    try:
        resp = requests.get(FALLBACK_FX_URL, timeout=FALLBACK_FX_TIMEOUT)
        data = resp.json()
    except Exception as e:
        logger.warning("Fallback FX [open.er-api.com]: excepción al llamar/parsear la respuesta: %r", e)
        return None

    rate = data.get("rates", {}).get("COP") if isinstance(data, dict) else None
    if data.get("result") == "success" and rate is not None:
        logger.info("Fallback FX [open.er-api.com]: USD/COP = %s", rate)
        return float(rate)
    logger.warning("Fallback FX [open.er-api.com]: respuesta inesperada (status=%s): %s",
                    resp.status_code if resp is not None else "?", data)
    return None


def fetch_historical_monthly_series(symbols: list[str], api_key: str | None,
                                     outputsize: int = 36) -> pd.DataFrame:
    """Cierres mensuales históricos por símbolo (tickers o pares de divisa
    como 'USD/COP'), vía Twelve Data time_series. Pide TODOS los símbolos en
    una sola llamada batched (Twelve Data soporta 'symbol=A,B,C') en vez de
    una llamada por símbolo, para no comerse el límite de créditos/minuto del
    plan gratuito. Devuelve columnas: simbolo, fecha, precio. DataFrame vacío
    si no hay key o falla la llamada."""
    empty = pd.DataFrame([], columns=["simbolo", "fecha", "precio"])
    symbols = list(dict.fromkeys(symbols))
    if not api_key:
        logger.warning("Twelve Data [time_series]: TWELVE_DATA_API_KEY no configurada, se omite la llamada")
        return empty
    if not symbols:
        return empty

    resp = None
    try:
        resp = requests.get(f"{TWELVE_DATA_BASE_URL}/time_series",
                             params={"symbol": ",".join(symbols), "interval": "1month",
                                     "outputsize": outputsize, "apikey": api_key},
                             timeout=TWELVE_DATA_TIMEOUT)
        data = resp.json()
    except Exception as e:
        _log_twelve_data_error("time_series", resp, None, exc=e)
        return empty

    # respuesta batch: {"AAPL": {"values": [...]}, "MSFT": {...}}; con un
    # solo símbolo, Twelve Data devuelve el objeto sin el wrapper por símbolo.
    if len(symbols) == 1:
        data = {symbols[0]: data}

    rows = []
    for symbol in symbols:
        entry = data.get(symbol)
        if not isinstance(entry, dict) or "values" not in entry:
            _log_twelve_data_error("time_series", resp, entry if isinstance(entry, dict) else data)
            continue
        for bar in entry.get("values", []):
            try:
                rows.append({"simbolo": symbol, "fecha": pd.Timestamp(bar["datetime"]),
                             "precio": float(bar["close"])})
            except (KeyError, ValueError) as e:
                logger.warning("Twelve Data [time_series]: barra inválida para %s: %r (%s)", symbol, bar, e)
    if rows:
        logger.info("Twelve Data [time_series]: %d barras mensuales obtenidas para %s",
                    len(rows), symbols)
    return pd.DataFrame(rows, columns=["simbolo", "fecha", "precio"])


# ------------------------------------------------------------------------------
# SERIE DE PRECIOS POR CICLO (histórico + en vivo)
# ------------------------------------------------------------------------------
def _asof_price(historial: pd.DataFrame, ciclo: str) -> float | None:
    """Último cierre mensual que cae DENTRO del ciclo (o antes).

    El corte es estricto contra el inicio del ciclo siguiente: con '<=' una
    barra fechada el día 1 del mes siguiente entraría en este ciclo y le
    pondría al ciclo el precio del mes que viene.
    """
    if historial.empty:
        return None
    fin_ciclo = pd.Timestamp(ciclo) + pd.DateOffset(months=1)
    candidatos = historial[historial["fecha"] < fin_ciclo]
    if candidatos.empty:
        return None
    return float(candidatos.iloc[-1]["precio"])


def build_variable_price_series(timeline_df: pd.DataFrame, ciclos: list[str],
                                 historical_df: pd.DataFrame,
                                 live_prices: dict[str, float],
                                 fallback_prices: dict[str, float] | None = None) -> pd.DataFrame:
    """Arma la serie de precio por ciclo para cada posición del ledger: usa el
    cierre mensual histórico de Twelve Data que corresponde al ciclo cuando
    está disponible, si no cae al último precio conocido del CSV; el último
    ciclo se sobreescribe con el precio en vivo cuando hay uno.

    Los ciclos activos salen del timeline (no de la fecha de la primera
    compra), así que una posición comprada a mitad de mes ya cuenta en el ciclo
    en que se compró.
    """
    ciclos_sorted = sorted(ciclos)
    fallback_prices = fallback_prices or {}
    rows = []
    if timeline_df.empty:
        return pd.DataFrame(rows, columns=["id_posicion", "ciclo", "precio"])

    for pos_id, tl in timeline_df.groupby("id_posicion"):
        historial = historical_df[historical_df["simbolo"] == pos_id].sort_values("fecha")
        activos = [c for c in ciclos_sorted if c in set(tl["ciclo"])]
        for ciclo in activos:
            precio = _asof_price(historial, ciclo)
            if precio is None:
                precio = fallback_prices.get(pos_id)
            if precio is None:
                continue
            rows.append({"id_posicion": pos_id, "ciclo": ciclo, "precio": precio})
        if rows and activos and pos_id in live_prices and rows[-1]["id_posicion"] == pos_id:
            rows[-1]["precio"] = live_prices[pos_id]

    return pd.DataFrame(rows, columns=["id_posicion", "ciclo", "precio"])


def build_fx_series(ciclos: list[str], live_rate: float | None) -> dict[str, float]:
    """Tasa USD/COP aplicada a todos los ciclos. Simplificación: no se arma
    un histórico real de FX (una llamada de time_series aparte) para no
    sumar cuota de Twelve Data en cada carga — se usa la tasa en vivo actual
    también para convertir ciclos pasados. Devuelve {} si no hay tasa."""
    if not live_rate:
        return {}
    return {ciclo: live_rate for ciclo in ciclos}


# ------------------------------------------------------------------------------
# CÓMPUTO POR CICLO
# ------------------------------------------------------------------------------
def _cycle_bounds(ciclo: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    inicio = pd.Timestamp(ciclo)
    fin = inicio + pd.DateOffset(months=1)
    return inicio, fin


def compute_fixed_income_cycle_returns(fixed_df: pd.DataFrame, ciclos: list[str]) -> pd.DataFrame:
    ciclos_sorted = sorted(ciclos)
    out = pd.DataFrame({"ciclo": ciclos_sorted})
    out["interes_renta_fija"] = 0.0
    out["valor_fin_ciclo_fija"] = 0.0

    for _, prod in fixed_df.iterrows():
        r_m = (1 + prod["tea"]) ** (1 / 12) - 1
        saldo = prod["capital_invertido"]
        for i, ciclo in enumerate(ciclos_sorted):
            inicio, fin = _cycle_bounds(ciclo)

            if prod["fecha_apertura"] >= fin:
                continue
            if pd.notna(prod["fecha_vencimiento"]) and prod["fecha_vencimiento"] <= inicio:
                continue

            activo_desde = max(inicio, prod["fecha_apertura"])
            activo_hasta = fin if pd.isna(prod["fecha_vencimiento"]) else min(fin, prod["fecha_vencimiento"])
            if activo_hasta <= activo_desde:
                continue

            dias_activos = (activo_hasta - activo_desde).days
            dias_ciclo = (fin - inicio).days
            proporcion = dias_activos / dias_ciclo if dias_ciclo else 0.0

            interes = saldo * r_m * proporcion
            out.loc[out["ciclo"] == ciclo, "interes_renta_fija"] += interes
            saldo += saldo * r_m * proporcion
            out.loc[out["ciclo"] == ciclo, "valor_fin_ciclo_fija"] += saldo

    return out


def compute_variable_cycle_returns(timeline_df: pd.DataFrame, price_df: pd.DataFrame,
                                    ciclos: list[str],
                                    cash_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """Valorización de mercado por ciclo, AJUSTADA POR FLUJOS DE CAPITAL.

    Para cada posición y ciclo:

        valorización = V_fin − V_inicio − flujo_neto

    con V = cantidad(ciclo) × precio(ciclo). Restar el flujo neto es lo que
    hace honesto el número: sin eso, el mes en que entra una compra nueva
    registraría todo el capital aportado como si fuera ganancia. Y en una
    venta, reincorporar el efectivo recibido deja la pérdida/ganancia
    realizada dentro del ciclo en que efectivamente ocurrió.

    Los dividendos se suman aparte: son ingreso en efectivo que nunca aparece
    en el valor de mercado de la posición.
    """
    ciclos_sorted = sorted(ciclos)
    out = pd.DataFrame({"ciclo": ciclos_sorted})
    out["valorizacion_renta_variable"] = 0.0
    out["valor_fin_ciclo_variable"] = 0.0
    out["dividendos_renta_variable"] = 0.0
    out["costo_base_variable"] = 0.0

    precios = (price_df.set_index(["id_posicion", "ciclo"])["precio"]
               if not price_df.empty else pd.Series(dtype=float))

    if not timeline_df.empty:
        for pos_id, tl in timeline_df.groupby("id_posicion"):
            tl = tl.set_index("ciclo")
            valor_anterior = 0.0
            for ciclo in ciclos_sorted:
                if ciclo not in tl.index:
                    continue
                fila = tl.loc[ciclo]
                flujo_neto = float(fila["flujo_neto"])
                precio = precios.get((pos_id, ciclo))
                if precio is None or pd.isna(precio):
                    # Sin precio para el ciclo no se inventa valorización: se
                    # arrastra el valor anterior más el capital que entró.
                    valor_fin = valor_anterior + flujo_neto
                else:
                    valor_fin = float(fila["cantidad"]) * float(precio)

                mask = out["ciclo"] == ciclo
                out.loc[mask, "valorizacion_renta_variable"] += valor_fin - valor_anterior - flujo_neto
                out.loc[mask, "valor_fin_ciclo_variable"] += valor_fin
                out.loc[mask, "costo_base_variable"] += float(fila["costo_base"])
                valor_anterior = valor_fin

    if cash_df is not None and not cash_df.empty:
        div = cash_df.set_index("ciclo")["dividendos"]
        out["dividendos_renta_variable"] = out["ciclo"].map(div).fillna(0.0)
        out["valorizacion_renta_variable"] += out["dividendos_renta_variable"]

    return out


def build_investment_cycle_summary(fixed_df: pd.DataFrame, timeline_df: pd.DataFrame,
                                    price_df: pd.DataFrame, ciclos: list[str],
                                    fx_by_cycle: dict[str, float] | None = None,
                                    cash_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """fx_by_cycle (USD->COP) es necesario para poder sumar el recaudo de
    renta variable (USD) con el de renta fija (COP) en las columnas
    combinadas. Si no está disponible, las columnas combinadas excluyen la
    renta variable en vez de sumar montos en monedas distintas por error."""
    fija = compute_fixed_income_cycle_returns(fixed_df, ciclos)
    variable = compute_variable_cycle_returns(timeline_df, price_df, ciclos, cash_df)

    cycle_df = fija.merge(variable, on="ciclo", how="outer").fillna(0.0)
    cycle_df = cycle_df.sort_values("ciclo").reset_index(drop=True)

    # Efectivo sin desplegar y aportes netos (USD), para que el valor del
    # portafolio y la tasa de retorno no ignoren la plata que está en la cuenta
    # pero todavía no comprada.
    if cash_df is not None and not cash_df.empty:
        caja = cash_df.set_index("ciclo")
        cycle_df["efectivo_variable"] = cycle_df["ciclo"].map(caja["efectivo"]).fillna(0.0)
        cycle_df["aportes_netos_variable"] = cycle_df["ciclo"].map(caja["aportes_netos"]).fillna(0.0)
    else:
        cycle_df["efectivo_variable"] = 0.0
        cycle_df["aportes_netos_variable"] = cycle_df["costo_base_variable"]

    cycle_df["valor_total_variable"] = cycle_df["valor_fin_ciclo_variable"] + cycle_df["efectivo_variable"]

    fx_by_cycle = fx_by_cycle or {}
    cycle_df["fx_disponible"] = cycle_df["ciclo"].map(lambda c: c in fx_by_cycle)
    cycle_df["valorizacion_renta_variable_cop"] = cycle_df.apply(
        lambda r: r["valorizacion_renta_variable"] * fx_by_cycle[r["ciclo"]] if r["fx_disponible"] else 0.0,
        axis=1)

    cycle_df["retorno_acumulado_fija"] = cycle_df["interes_renta_fija"].cumsum()
    cycle_df["retorno_acumulado_variable"] = cycle_df["valorizacion_renta_variable"].cumsum()
    cycle_df["retorno_acumulado_variable_cop"] = cycle_df["valorizacion_renta_variable_cop"].cumsum()
    cycle_df["retorno_acumulado_total"] = cycle_df["retorno_acumulado_fija"] + cycle_df["retorno_acumulado_variable_cop"]

    cycle_df["mom_fija"] = cycle_df["interes_renta_fija"].diff().fillna(cycle_df["interes_renta_fija"])
    cycle_df["mom_variable"] = cycle_df["valorizacion_renta_variable"].diff().fillna(cycle_df["valorizacion_renta_variable"])
    cycle_df["mom_variable_cop"] = cycle_df["valorizacion_renta_variable_cop"].diff().fillna(cycle_df["valorizacion_renta_variable_cop"])
    cycle_df["mom_total"] = cycle_df["mom_fija"] + cycle_df["mom_variable_cop"]

    return cycle_df


def summarize_investment_kpis(cycle_df: pd.DataFrame) -> dict:
    if cycle_df.empty:
        zero = {"retorno_total": 0.0, "mom_delta": 0.0}
        return {"combinado": zero, "renta_fija": zero,
                "renta_variable": {**zero, "efectivo": 0.0, "aportes_netos": 0.0,
                                   "costo_base": 0.0, "valor_mercado": 0.0,
                                   "dividendos_acum": 0.0},
                "fx_disponible": False}

    last = cycle_df.iloc[-1]
    return {
        "combinado": {"retorno_total": last["retorno_acumulado_total"], "mom_delta": last["mom_total"]},
        "renta_fija": {"retorno_total": last["retorno_acumulado_fija"], "mom_delta": last["mom_fija"]},
        "renta_variable": {
            "retorno_total": last["retorno_acumulado_variable"],
            "mom_delta": last["mom_variable"],
            "efectivo": last.get("efectivo_variable", 0.0),
            "aportes_netos": last.get("aportes_netos_variable", 0.0),
            "costo_base": last.get("costo_base_variable", 0.0),
            "valor_mercado": last.get("valor_fin_ciclo_variable", 0.0),
            "dividendos_acum": cycle_df["dividendos_renta_variable"].sum(),
        },
        "fx_disponible": bool(last["fx_disponible"]),
    }
