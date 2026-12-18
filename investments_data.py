"""
================================================================================
DATOS DE INVERSIONES
================================================================================
Reconstruye el portafolio de renta fija y renta variable desde dos historiales
(CSV) guardados en un Blob Storage de Azure separado del que usa el dashboard
de gastos (o localmente vía INVESTMENTS_LOCAL_PATH para pruebas), y trae
precios en vivo + tasa USD/COP desde Twelve Data.

Dos archivos, dos historiales, y de ahí se reconstruye todo el portafolio:

  - `Transacciones.csv` (renta variable): aportes, compras, ventas, dividendos
    y retiros. Export de la hoja "Historial de Transacciones" del libro
    Portafolio_Activo.ods. De ahí salen, ciclo por ciclo, la cantidad de
    acciones, el costo base (promedio ponderado), el efectivo y los aportes.
  - `Movimientos_Fijo.csv` (renta fija): aperturas, aportes, retiros, cambios
    de tasa y vencimientos de CDT, alcancías y bolsillos. La fila `Apertura`
    trae además el instrumento, la entidad y el vencimiento pactado.

No hay foto del portafolio contra la cual conciliar: en el libro la foto se
calcula desde el mismo historial, así que no era un control independiente.
En su lugar, las inconsistencias internas del historial (vender más de lo
que se tiene, retirar más del saldo, efectivo negativo, tipos desconocidos)
se juntan en una lista de `avisos` que la app muestra.

CICLOS: un ciclo 'YYYY-MM' va del día 17 de ese mes al 16 del siguiente, el
mismo corte que usa el pipeline de gastos (ver cycle_of / _cycle_bounds).

Esquemas internos (agnósticos de la fuente, para que cambiar de dónde vienen
los datos no obligue a tocar el resto del código):
  - fixed_mov_df: fecha, ciclo, id_producto, tipo, monto, tea, flujo,
                 instrumento, entidad, vencimiento_pactado
  - fixed_timeline_df: id_producto, ciclo, capital, saldo, tea, interes,
                 flujo_neto, activo
  - fixed_df:    id_producto, tipo_producto, entidad, capital_invertido, tea,
                 fecha_apertura, fecha_vencimiento, saldo, activo (una fila
                 por producto, estado actual)
  - tx_df:       fecha, ciclo, ticker, nombre, tipo, componente, cantidad,
                 precio, comision, monto, flujo_efectivo
  - timeline_df: id_posicion, ciclo, cantidad, costo_base, flujo_neto
  - cash_df:     ciclo, efectivo, aportes_netos, dividendos
  - var_pos_df:  id_posicion, ticker, nombre, cantidad, precio_compra,
                 costo_base, precio_referencia, moneda, fecha_compra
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


def _avisar(avisos: list[str] | None, msg: str, *args) -> None:
    """Registra una inconsistencia del historial en el log y, si se pasó una
    lista, también ahí, para que la app la muestre en pantalla."""
    logger.warning(msg, *args)
    if avisos is not None:
        avisos.append(msg % args if args else msg)


# ------------------------------------------------------------------------------
# CICLOS (corte del día 17, igual que gastos)
# ------------------------------------------------------------------------------
CYCLE_START_DAY = 17


def cycle_of(fecha) -> str:
    """Ciclo 'YYYY-MM' de una fecha: día >= 17 -> ese mes; día < 17 -> mes
    anterior. Correr la fecha 16 días hacia atrás hace exactamente eso (el 17
    cae en el día 1 del mismo mes; el 16, en el mes anterior) sin casos
    especiales para meses de distinta longitud."""
    return (pd.Timestamp(fecha) - pd.Timedelta(days=CYCLE_START_DAY - 1)).strftime("%Y-%m")


def assign_cycle(fechas: pd.Series) -> pd.Series:
    """Versión vectorizada de cycle_of (misma regla)."""
    return (pd.to_datetime(fechas) - pd.Timedelta(days=CYCLE_START_DAY - 1)).dt.strftime("%Y-%m")


def cycle_range(desde: str, hasta: str) -> list[str]:
    """Todos los ciclos entre dos ciclos (inclusive), sin huecos. Importa para
    la renta fija: un ciclo faltante en la lista es interés que no se reporta."""
    if desde > hasta:
        return []
    return [str(p) for p in pd.period_range(desde, hasta, freq="M")]


def _cycle_bounds(ciclo: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """[YYYY-MM-17, YYYY-(MM+1)-17): inicio incluido, fin excluido."""
    inicio = pd.Timestamp(ciclo) + pd.Timedelta(days=CYCLE_START_DAY - 1)
    fin = inicio + pd.DateOffset(months=1)
    return inicio, fin


# ------------------------------------------------------------------------------
# HISTORIAL DE RENTA FIJA (fuente de verdad de CDT / alcancías / bolsillos)
# ------------------------------------------------------------------------------
FIJO_APERTURA = "Apertura"
FIJO_APORTE = "Aporte"
FIJO_RETIRO = "Retiro"
FIJO_CAMBIO_TASA = "CambioTasa"
FIJO_VENCIMIENTO = "Vencimiento"

# Igual que en Transacciones.csv: el CSV guarda la magnitud y el signo lo da
# el tipo. En un vencimiento el monto real que sale es el saldo calculado (ver
# _aplicar_movimiento_fijo); el signo acá es solo para la columna `flujo`.
_SIGNO_FIJO = {
    FIJO_APERTURA: +1,
    FIJO_APORTE: +1,
    FIJO_RETIRO: -1,
    FIJO_CAMBIO_TASA: 0,
    FIJO_VENCIMIENTO: -1,
}

_FIXED_MOV_COLS = ["fecha", "ciclo", "id_producto", "tipo", "monto", "tea", "flujo",
                   "instrumento", "entidad", "vencimiento_pactado"]
_FIXED_TIMELINE_COLS = ["id_producto", "ciclo", "capital", "saldo", "tea",
                        "interes", "flujo_neto", "activo"]
FIXED_COLS = ["id_producto", "tipo_producto", "entidad", "capital_invertido", "tea",
              "fecha_apertura", "fecha_vencimiento", "saldo", "activo"]


def load_fixed_movements(df_raw: pd.DataFrame, avisos: list[str] | None = None) -> pd.DataFrame:
    """Normaliza el historial de renta fija (Movimientos_Fijo.csv).

    Columnas obligatorias: Fecha, Producto, Tipo (Apertura/Aporte/Retiro/
    CambioTasa/Vencimiento), Monto (COP) (magnitud; el signo lo da Tipo),
    TEA (%) (obligatoria en Apertura y CambioTasa).

    Columnas opcionales, que solo se leen en las filas `Apertura`:
    Instrumento (CDT, Alcancía, Bolsillo...), Entidad y Fecha Vencimiento
    (el vencimiento pactado; vacío si no aplica). Notas se ignora.

    Una Apertura o un CambioTasa sin TEA hace imposible calcular el interés,
    así que se rechaza el archivo en vez de inventar una tasa.
    """
    faltantes = [c for c in ("Fecha", "Producto", "Tipo", "Monto (COP)", "TEA (%)")
                 if c not in df_raw.columns]
    if faltantes:
        raise ValueError(f"Movimientos_Fijo.csv: faltan columnas obligatorias {faltantes}")

    def texto(columna):
        if columna not in df_raw.columns:
            return pd.Series("", index=df_raw.index)
        return df_raw[columna].fillna("").astype(str).str.strip()

    df = pd.DataFrame({
        "fecha": pd.to_datetime(df_raw["Fecha"]).dt.normalize(),
        "id_producto": df_raw["Producto"].astype(str).str.strip(),
        "tipo": df_raw["Tipo"].astype(str).str.strip(),
        "monto": pd.to_numeric(df_raw["Monto (COP)"], errors="coerce").fillna(0.0).abs(),
        "tea": pd.to_numeric(df_raw["TEA (%)"], errors="coerce") / 100.0,
        "instrumento": texto("Instrumento"),
        "entidad": texto("Entidad"),
        "vencimiento_pactado": pd.to_datetime(
            df_raw["Fecha Vencimiento"] if "Fecha Vencimiento" in df_raw.columns
            else pd.Series(pd.NaT, index=df_raw.index), errors="coerce").dt.normalize(),
    })

    sin_tasa = df[df["tipo"].isin([FIJO_APERTURA, FIJO_CAMBIO_TASA]) & df["tea"].isna()]
    if not sin_tasa.empty:
        detalle = ", ".join(f"{r.id_producto} {r.tipo} {r.fecha.date()}"
                            for r in sin_tasa.itertuples())
        raise ValueError(f"Movimientos_Fijo.csv: falta 'TEA (%)' en {detalle}")

    desconocidos = sorted(set(df["tipo"]) - set(_SIGNO_FIJO))
    if desconocidos:
        _avisar(avisos, "Renta fija: tipos de movimiento no reconocidos, se ignoran: %s",
                desconocidos)

    df["ciclo"] = assign_cycle(df["fecha"])
    df["flujo"] = df["tipo"].map(_SIGNO_FIJO).fillna(0).astype(float) * df["monto"]
    return df[_FIXED_MOV_COLS].sort_values("fecha", kind="stable").reset_index(drop=True)


def scheduled_maturities(fixed_mov_df: pd.DataFrame) -> dict:
    """{producto: vencimiento pactado de su última Apertura}. Cierra los
    productos cuyo historial no registra el movimiento `Vencimiento`."""
    aperturas = fixed_mov_df[fixed_mov_df["tipo"] == FIJO_APERTURA]
    ultimas = aperturas.sort_values("fecha", kind="stable").groupby("id_producto").tail(1)
    ultimas = ultimas.dropna(subset=["vencimiento_pactado"])
    return dict(zip(ultimas["id_producto"], ultimas["vencimiento_pactado"]))


def _tasa_mensual(tea: float) -> float:
    return (1 + tea) ** (1 / 12) - 1 if pd.notna(tea) else 0.0


def _con_vencimiento_implicito(producto: str, eventos: list[tuple], vencimiento) -> list[tuple]:
    """Agrega el vencimiento pactado como evento cuando el historial no
    registra uno para la vida actual del producto (posterior a su última
    Apertura). Sin esto, un CDT con fecha de vencimiento conocida seguiría
    rindiendo para siempre si nadie anota el movimiento `Vencimiento`."""
    if vencimiento is None or pd.isna(vencimiento):
        return eventos
    aperturas = [e[0] for e in eventos if e[1] == FIJO_APERTURA]
    if not aperturas:
        return eventos
    ultima_apertura = max(aperturas)
    vencimiento = pd.Timestamp(vencimiento).normalize()
    if vencimiento <= ultima_apertura:
        return eventos
    if any(e[1] == FIJO_VENCIMIENTO and e[0] >= ultima_apertura for e in eventos):
        return eventos
    # sort estable: si cae el mismo día que otro movimiento, va después
    return sorted(eventos + [(vencimiento, FIJO_VENCIMIENTO, 0.0, float("nan"))],
                  key=lambda e: e[0])


def _aplicar_movimiento_fijo(producto: str, estado: dict, fecha: pd.Timestamp,
                             tipo: str, monto: float, tea: float,
                             avisos: list[str] | None = None) -> float:
    """Aplica un movimiento al estado del producto y devuelve el flujo de
    efectivo que entra (+) o sale (−) del producto."""
    dia = fecha.date()
    if tipo not in _SIGNO_FIJO:
        return 0.0  # tipo desconocido: ya se avisó en load_fixed_movements
    if tipo == FIJO_APERTURA:
        if estado["activo"]:
            # Otra Apertura con el producto abierto: se trata como aporte.
            _avisar(avisos, "Renta fija: Apertura de %s el %s con el producto ya abierto; "
                    "se suma como aporte", producto, dia)
            if pd.notna(tea) and abs(tea - estado["tea"]) > 1e-12:
                _avisar(avisos, "Renta fija: esa Apertura de %s trae otra TEA (%.4f%% vs %.4f%%); "
                        "se mantiene la vigente: usa CambioTasa para cambiarla",
                        producto, tea * 100, estado["tea"] * 100)
        else:
            estado.update(activo=True, capital=0.0, saldo=0.0, tea=float(tea))
        estado["capital"] += monto
        estado["saldo"] += monto
        return monto

    if not estado["activo"]:
        if tipo != FIJO_VENCIMIENTO:
            _avisar(avisos, "Renta fija: %s de %s el %s sobre un producto sin abrir o ya "
                    "vencido; se ignora", tipo, producto, dia)
        return 0.0

    if tipo == FIJO_APORTE:
        estado["capital"] += monto
        estado["saldo"] += monto
        return monto
    if tipo == FIJO_RETIRO:
        if monto > estado["saldo"] + 1e-6:
            _avisar(avisos, "Renta fija: retiro de %s el %s por %.2f supera el saldo %.2f; "
                    "se retira el saldo", producto, dia, monto, estado["saldo"])
        retirado = min(monto, estado["saldo"])
        estado["saldo"] -= retirado
        estado["capital"] = max(0.0, estado["capital"] - retirado)
        return -retirado
    if tipo == FIJO_CAMBIO_TASA:
        estado["tea"] = float(tea)
        return 0.0
    if tipo == FIJO_VENCIMIENTO:
        pagado = estado["saldo"]
        estado.update(activo=False, capital=0.0, saldo=0.0)
        return -pagado
    return 0.0


def build_fixed_timeline(fixed_mov_df: pd.DataFrame, ciclos: list[str],
                         avisos: list[str] | None = None) -> pd.DataFrame:
    """Estado de cada producto de renta fija al CIERRE de cada ciclo, más el
    interés y el flujo de capital DURANTE el ciclo.

    Cada movimiento se aplica en su fecha exacta: el interés del ciclo se
    calcula por tramos de días, cada uno con el saldo y la TEA vigentes en ese
    tramo, así que un aporte, un retiro o un cambio de tasa a mitad de ciclo
    solo afecta los días desde su fecha (nunca hacia atrás).

        interés_tramo = saldo × r_mensual(TEA) × días_tramo / días_ciclo

    El interés se capitaliza al cierre del ciclo (como hacía el cálculo
    anterior). El capital aportado NO es interés: entra por `flujo_neto`, que
    cumple saldo_fin − saldo_inicio − flujo_neto = interés. Si el producto
    vence a mitad de ciclo, el interés de ese ciclo se paga junto con el saldo.

    El vencimiento pactado de la Apertura cierra los productos cuyo historial
    no registra el `Vencimiento` (ver _con_vencimiento_implicito).
    """
    ciclos_sorted = sorted(ciclos)
    if not ciclos_sorted or fixed_mov_df.empty:
        return pd.DataFrame([], columns=_FIXED_TIMELINE_COLS)

    pedidos = set(ciclos_sorted)
    ultimo = ciclos_sorted[-1]
    _, fin_ultimo = _cycle_bounds(ultimo)
    vencimientos = scheduled_maturities(fixed_mov_df)

    rows = []
    movs_ordenados = fixed_mov_df.sort_values("fecha", kind="stable")
    for producto, movs in movs_ordenados.groupby("id_producto", sort=False):
        eventos = [(t.fecha, t.tipo, float(t.monto), t.tea) for t in movs.itertuples()]
        eventos = _con_vencimiento_implicito(producto, eventos, vencimientos.get(producto))

        posteriores = [e for e in eventos if e[0] >= fin_ultimo and e[1] != FIJO_VENCIMIENTO]
        if posteriores:
            _avisar(avisos, "Renta fija: %s tiene movimientos posteriores al último ciclo "
                    "(%s); no se reflejan", producto, ultimo)

        estado = {"activo": False, "capital": 0.0, "saldo": 0.0, "tea": 0.0}
        idx = 0
        # Se recorren TODOS los ciclos desde el primer movimiento (aunque no
        # estén pedidos) para que el saldo capitalice sin huecos.
        for ciclo in cycle_range(cycle_of(eventos[0][0]), ultimo):
            inicio, fin = _cycle_bounds(ciclo)
            dias_ciclo = (fin - inicio).days
            interes = 0.0
            flujo = 0.0
            cursor = inicio
            while idx < len(eventos) and eventos[idx][0] < fin:
                fecha, tipo, monto, tea = eventos[idx]
                idx += 1
                if estado["activo"] and fecha > cursor:
                    interes += (estado["saldo"] * _tasa_mensual(estado["tea"])
                                * (fecha - cursor).days / dias_ciclo)
                cursor = max(cursor, fecha)
                flujo += _aplicar_movimiento_fijo(producto, estado, fecha, tipo, monto, tea,
                                                  avisos)

            if estado["activo"]:
                interes += (estado["saldo"] * _tasa_mensual(estado["tea"])
                            * (fin - cursor).days / dias_ciclo)
                estado["saldo"] += interes
            else:
                # venció en el ciclo: el interés devengado sale con el saldo
                flujo -= interes

            if ciclo in pedidos:
                rows.append({"id_producto": producto, "ciclo": ciclo,
                             "capital": estado["capital"], "saldo": estado["saldo"],
                             "tea": estado["tea"], "interes": interes,
                             "flujo_neto": flujo, "activo": estado["activo"]})

    return pd.DataFrame(rows, columns=_FIXED_TIMELINE_COLS)


def derive_fixed_from_ledger(fixed_timeline_df: pd.DataFrame,
                             fixed_mov_df: pd.DataFrame) -> pd.DataFrame:
    """Una fila por producto con su estado al cierre del último ciclo: capital
    neto aportado, saldo (capital + interés capitalizado) y TEA vigente.

    Instrumento, entidad y vencimiento salen de la última Apertura del
    producto; si hay un `Vencimiento` registrado después de ella, manda ese.
    Un producto con varios aportes aparece una sola vez.
    """
    if fixed_timeline_df.empty:
        return pd.DataFrame([], columns=FIXED_COLS)

    estado_final = (fixed_timeline_df.sort_values("ciclo", kind="stable")
                    .groupby("id_producto", sort=False).tail(1).set_index("id_producto"))

    rows = []
    for producto in dict.fromkeys(fixed_mov_df["id_producto"]):
        if producto not in estado_final.index:
            continue
        fin = estado_final.loc[producto]
        movs = fixed_mov_df[fixed_mov_df["id_producto"] == producto]
        aperturas = movs[movs["tipo"] == FIJO_APERTURA]
        ultima = aperturas.iloc[-1] if not aperturas.empty else None
        desde = ultima["fecha"] if ultima is not None else movs["fecha"].min()
        venc_hist = movs[(movs["tipo"] == FIJO_VENCIMIENTO) & (movs["fecha"] >= desde)]["fecha"]
        if not venc_hist.empty:
            fecha_vencimiento = venc_hist.max()
        elif ultima is not None:
            fecha_vencimiento = ultima["vencimiento_pactado"]
        else:
            fecha_vencimiento = pd.NaT
        rows.append({
            "id_producto": producto,
            "tipo_producto": (ultima["instrumento"] if ultima is not None else "") or "—",
            "entidad": (ultima["entidad"] if ultima is not None else "") or "—",
            "capital_invertido": float(fin["capital"]),
            "tea": float(fin["tea"]),
            "fecha_apertura": aperturas["fecha"].min() if not aperturas.empty else movs["fecha"].min(),
            "fecha_vencimiento": fecha_vencimiento,
            "saldo": float(fin["saldo"]),
            "activo": bool(fin["activo"]),
        })
    return pd.DataFrame(rows, columns=FIXED_COLS)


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


def load_transactions(df_raw: pd.DataFrame, avisos: list[str] | None = None) -> pd.DataFrame:
    """Normaliza el historial de transacciones (Transacciones.csv) al esquema
    interno.

    Columnas obligatorias: Fecha, Ticker, Tipo, Monto Total (USD).
    Opcionales: Nombre (nombre del activo; basta en la primera compra),
    Componente, Cantidad, Precio (USD), Comision (USD). El resto (Regla
    Disparada, Saldo Efectivo Resultante, Tesis Vinculada, Notas) se ignora.

    `Ticker` viene vacío en los movimientos que solo mueven efectivo (aportes y
    retiros). El orden del archivo se preserva dentro de un mismo día (sort
    estable), porque en una fecha puede haber una venta que financia una compra
    y el orden importa para la cadena de efectivo.
    """
    faltantes = [c for c in ("Fecha", "Ticker", "Tipo", "Monto Total (USD)")
                 if c not in df_raw.columns]
    if faltantes:
        raise ValueError(f"Transacciones.csv: faltan columnas obligatorias {faltantes}")

    vacia = pd.Series(float("nan"), index=df_raw.index)
    df = pd.DataFrame({
        "fecha": pd.to_datetime(df_raw["Fecha"]),
        "ticker": df_raw["Ticker"].fillna("").astype(str).str.strip(),
        "nombre": df_raw.get("Nombre", pd.Series("", index=df_raw.index)).fillna("").astype(str).str.strip(),
        "tipo": df_raw["Tipo"].astype(str).str.strip(),
        "componente": df_raw.get("Componente", pd.Series("", index=df_raw.index)).fillna("").astype(str).str.strip(),
        # columnas opcionales: si faltan, Series de NaN (no None, que rompe to_numeric)
        "cantidad": pd.to_numeric(df_raw.get("Cantidad", vacia), errors="coerce").fillna(0.0),
        "precio": pd.to_numeric(df_raw.get("Precio (USD)", vacia), errors="coerce"),
        "comision": pd.to_numeric(df_raw.get("Comision (USD)", vacia), errors="coerce").fillna(0.0),
        "monto": pd.to_numeric(df_raw["Monto Total (USD)"], errors="coerce").fillna(0.0).abs(),
    })
    df["ciclo"] = assign_cycle(df["fecha"])
    df["flujo_efectivo"] = df["tipo"].map(_SIGNO_EFECTIVO).fillna(0).astype(float) * df["monto"]

    desconocidos = sorted(set(df["tipo"]) - set(_SIGNO_EFECTIVO))
    if desconocidos:
        _avisar(avisos, "Renta variable: tipos de transacción no reconocidos, se ignoran "
                "para el efectivo y la cantidad: %s", desconocidos)
    sin_cantidad = df[df["tipo"].isin([TX_COMPRA, TX_VENTA]) & (df["cantidad"] <= 0)]
    for r in sin_cantidad.itertuples():
        _avisar(avisos, "Renta variable: %s de %s el %s sin Cantidad; mueve efectivo "
                "pero no acciones", r.tipo, r.ticker or "(sin ticker)", r.fecha.date())

    return df.sort_values("fecha", kind="stable").reset_index(drop=True)


def build_position_timeline(tx_df: pd.DataFrame, ciclos: list[str],
                            avisos: list[str] | None = None) -> pd.DataFrame:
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
                    _avisar(avisos, "Renta variable: venta de %s acc de %s el %s supera las "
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
        _avisar(avisos, "Renta variable: hay transacciones en ciclos posteriores al último "
                "ciclo conocido (%s); no se reflejan en el histórico", pendientes)

    return pd.DataFrame(rows, columns=columnas)


def build_cash_timeline(tx_df: pd.DataFrame, ciclos: list[str],
                        avisos: list[str] | None = None) -> pd.DataFrame:
    """Efectivo sin desplegar y aportes netos acumulados al cierre de cada
    ciclo, más los dividendos cobrados DURANTE el ciclo.

    El efectivo importa porque un aporte que todavía no se desplegó no es
    ganancia ni pérdida: sin esta serie, el portafolio parece más chico de lo
    que es (o el retorno más grande, si se divide por un capital incompleto).

    Si el efectivo queda negativo (se gastó plata que el historial no muestra
    entrando), se avisa una vez: casi siempre es un Aporte sin registrar.
    """
    ciclos_sorted = sorted(ciclos)
    columnas = ["ciclo", "efectivo", "aportes_netos", "dividendos"]
    avisado_negativo = False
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
            if efectivo < -0.01 and not avisado_negativo:
                avisado_negativo = True
                _avisar(avisos, "Renta variable: el efectivo queda en %.2f USD tras %s de %s "
                        "el %s; probablemente falta registrar un Aporte",
                        efectivo, tx.tipo, tx.ticker or "efectivo", tx.fecha.date())
            if tx.tipo == TX_APORTE:
                aportes_netos += tx.monto
            elif tx.tipo == TX_RETIRO:
                aportes_netos -= tx.monto
            elif tx.tipo == TX_DIVIDENDO:
                dividendos += tx.monto
        rows.append({"ciclo": ciclo, "efectivo": efectivo,
                     "aportes_netos": aportes_netos, "dividendos": dividendos})

    return pd.DataFrame(rows, columns=columnas)


def derive_positions_from_ledger(tx_df: pd.DataFrame) -> pd.DataFrame:
    """Posiciones vivas reconstruidas desde el ledger, en el esquema interno de
    renta variable. `precio_compra` es el costo promedio ponderado CON comisión
    (el break-even real), no el precio de una sola entrada.

    `nombre` es el último valor no vacío de la columna Nombre para el ticker
    (o el ticker si nunca se llenó). `precio_referencia` es el precio de la
    última compra o venta: el respaldo cuando Twelve Data falla. Las
    posiciones liquidadas por completo se excluyen.
    """
    columnas = ["id_posicion", "ticker", "nombre", "cantidad", "precio_compra",
                "costo_base", "precio_referencia", "moneda", "fecha_compra"]

    operaciones = tx_df[(tx_df["ticker"] != "") & (tx_df["tipo"].isin([TX_COMPRA, TX_VENTA]))]
    if operaciones.empty:
        return pd.DataFrame([], columns=columnas)

    tickers = list(dict.fromkeys(operaciones["ticker"]))
    # Un solo ciclo final: el estado acumulado de TODAS las transacciones.
    ciclo_final = operaciones["ciclo"].max()
    final = build_position_timeline(operaciones, [ciclo_final]).set_index("id_posicion")

    rows = []
    for ticker in tickers:
        cantidad = float(final.loc[ticker, "cantidad"])
        if cantidad <= 1e-9:
            continue
        costo_base = float(final.loc[ticker, "costo_base"])
        ops = operaciones[operaciones["ticker"] == ticker]
        nombres = [n for n in tx_df.loc[tx_df["ticker"] == ticker, "nombre"] if n]
        ultima = ops.iloc[-1]
        if pd.notna(ultima["precio"]) and ultima["precio"] > 0:
            precio_ref = float(ultima["precio"])
        elif ultima["cantidad"] > 0:
            precio_ref = float(ultima["monto"]) / float(ultima["cantidad"])
        else:
            precio_ref = costo_base / cantidad
        rows.append({
            "id_posicion": ticker,
            "ticker": ticker,
            "nombre": nombres[-1] if nombres else ticker,
            "cantidad": cantidad,
            "precio_compra": costo_base / cantidad,
            "costo_base": costo_base,
            "precio_referencia": precio_ref,
            "moneda": "USD",
            "fecha_compra": ops["fecha"].min(),
        })
    return pd.DataFrame(rows, columns=columnas)


# ------------------------------------------------------------------------------
# TWELVE DATA (precios en vivo + tasa USD/COP)
# ------------------------------------------------------------------------------
def fetch_live_prices(tickers: list[str], api_key: str | None) -> dict[str, float]:
    """Precio actual por ticker. Devuelve {} si no hay API key o falla la
    llamada (el resto del código debe hacer fallback al precio de la última operación)."""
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


def fetch_historical_daily_series(symbols: list[str], api_key: str | None,
                                   desde=None) -> pd.DataFrame:
    """Cierres DIARIOS históricos por símbolo vía Twelve Data time_series, desde
    `desde` (inclusive) hasta hoy. Diarios y no mensuales porque el ciclo
    cierra el día 16: con barras mensuales el precio de fin de ciclo era el
    del fin de mes anterior, con ~2 semanas de desfase.

    Pide TODOS los símbolos en una sola llamada batched ('symbol=A,B,C'), lo
    que ahorra viajes de red. Twelve Data cobra 1 crédito por símbolo sin
    importar cuántas barras devuelva, así que pasar de mensual a diario no
    gasta más cuota. Con `start_date`, Twelve Data devuelve hasta `outputsize`
    barras (máx. 5000, ~20 años bursátiles). Si `desde` es None se piden las
    últimas 5000 barras.

    Devuelve columnas: simbolo, fecha, precio (ordenado por símbolo y fecha).
    DataFrame vacío si no hay key o falla la llamada."""
    empty = pd.DataFrame([], columns=["simbolo", "fecha", "precio"])
    symbols = list(dict.fromkeys(symbols))
    if not api_key:
        logger.warning("Twelve Data [time_series]: TWELVE_DATA_API_KEY no configurada, se omite la llamada")
        return empty
    if not symbols:
        return empty

    params = {"symbol": ",".join(symbols), "interval": "1day",
              "outputsize": 5000, "apikey": api_key}
    if desde is not None and pd.notna(desde):
        params["start_date"] = pd.Timestamp(desde).strftime("%Y-%m-%d")

    resp = None
    try:
        resp = requests.get(f"{TWELVE_DATA_BASE_URL}/time_series", params=params,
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
                rows.append({"simbolo": symbol, "fecha": pd.Timestamp(bar["datetime"]).normalize(),
                             "precio": float(bar["close"])})
            except (KeyError, ValueError) as e:
                logger.warning("Twelve Data [time_series]: barra inválida para %s: %r (%s)", symbol, bar, e)
    if rows:
        logger.info("Twelve Data [time_series]: %d barras diarias obtenidas para %s",
                    len(rows), symbols)
    # Twelve Data entrega las barras de la más reciente a la más antigua.
    return (pd.DataFrame(rows, columns=["simbolo", "fecha", "precio"])
            .sort_values(["simbolo", "fecha"], kind="stable").reset_index(drop=True))


# ------------------------------------------------------------------------------
# SERIE DE PRECIOS POR CICLO (histórico + en vivo)
# ------------------------------------------------------------------------------
def _asof_price(historial: pd.DataFrame, ciclo: str) -> float | None:
    """Último cierre diario ANTES del fin del ciclo (el día 17 del mes
    siguiente): el del 16, o el del último día hábil anterior si el 16 cae en
    fin de semana o festivo. En el ciclo en curso es el cierre más reciente,
    que durante la sesión es el precio de hoy.

    `historial` debe venir ordenado por fecha ascendente.
    """
    if historial.empty:
        return None
    _, fin_ciclo = _cycle_bounds(ciclo)
    candidatos = historial[historial["fecha"] < fin_ciclo]
    if candidatos.empty:
        return None
    return float(candidatos.iloc[-1]["precio"])


def build_variable_price_series(timeline_df: pd.DataFrame, ciclos: list[str],
                                 historical_df: pd.DataFrame,
                                 live_prices: dict[str, float],
                                 fallback_prices: dict[str, float] | None = None) -> pd.DataFrame:
    """Arma la serie de precio por ciclo para cada posición del ledger: usa el
    cierre diario histórico de Twelve Data del último día hábil del ciclo
    cuando está disponible, si no cae al precio de la última operación del
    historial; el último ciclo se sobreescribe con el precio en vivo cuando hay
    uno.

    Los ciclos activos salen del timeline (no de la fecha de la primera
    compra), así que una posición comprada a mitad de ciclo ya cuenta en el
    ciclo en que se compró.
    """
    ciclos_sorted = sorted(ciclos)
    fallback_prices = fallback_prices or {}
    rows = []
    if timeline_df.empty:
        return pd.DataFrame(rows, columns=["id_posicion", "ciclo", "precio"])

    for pos_id, tl in timeline_df.groupby("id_posicion"):
        historial = (historical_df[historical_df["simbolo"] == pos_id]
                     .sort_values("fecha", kind="stable"))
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
def compute_fixed_income_cycle_returns(fixed_timeline_df: pd.DataFrame, ciclos: list[str]) -> pd.DataFrame:
    """Interés devengado y saldo de la renta fija por ciclo, sumando todos los
    productos del timeline (ver build_fixed_timeline)."""
    out = pd.DataFrame({"ciclo": sorted(ciclos)})
    if fixed_timeline_df.empty:
        out["interes_renta_fija"] = 0.0
        out["valor_fin_ciclo_fija"] = 0.0
        return out
    por_ciclo = fixed_timeline_df.groupby("ciclo")[["interes", "saldo"]].sum()
    out["interes_renta_fija"] = out["ciclo"].map(por_ciclo["interes"]).fillna(0.0)
    out["valor_fin_ciclo_fija"] = out["ciclo"].map(por_ciclo["saldo"]).fillna(0.0)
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


def build_investment_cycle_summary(fixed_timeline_df: pd.DataFrame, timeline_df: pd.DataFrame,
                                    price_df: pd.DataFrame, ciclos: list[str],
                                    fx_by_cycle: dict[str, float] | None = None,
                                    cash_df: pd.DataFrame | None = None) -> pd.DataFrame:
    """fx_by_cycle (USD->COP) es necesario para poder sumar el recaudo de
    renta variable (USD) con el de renta fija (COP) en las columnas
    combinadas. Si no está disponible, las columnas combinadas excluyen la
    renta variable en vez de sumar montos en monedas distintas por error."""
    fija = compute_fixed_income_cycle_returns(fixed_timeline_df, ciclos)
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
