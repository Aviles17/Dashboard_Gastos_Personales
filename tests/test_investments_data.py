"""
Tests de investments_data.py (funciones puras de pandas, sin Streamlit).

Ejecutar desde la raíz del repo:
    python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import investments_data as inv  # noqa: E402

CICLOS = inv.cycle_range("2026-06", "2027-01")


def _r(tea_pct):
    return (1 + tea_pct / 100) ** (1 / 12) - 1


def _movs(*filas):
    """Arma un Movimientos_Fijo.csv en memoria: (fecha, producto, tipo, monto, tea%)."""
    return inv.load_fixed_movements(pd.DataFrame(
        [{"Fecha": f, "Producto": p, "Tipo": t, "Monto (COP)": m, "TEA (%)": tea, "Notas": ""}
         for f, p, t, m, tea in filas]))


def _foto(*filas):
    """Arma un Portafolio_Fijo.csv en memoria: (producto, capital, tea%, apertura, vencimiento)."""
    return inv.load_fixed_income(pd.DataFrame(
        [{"Producto": p, "Tipo": "CDT", "Entidad": "Banco", "Capital Invertido (COP)": c,
          "TEA (%)": tea, "Moneda": "COP", "Fecha Apertura": a, "Fecha Vencimiento": v, "Notas": ""}
         for p, c, tea, a, v in filas]))


def _interes(timeline, producto="BOL-001"):
    t = timeline[timeline["id_producto"] == producto]
    return dict(zip(t["ciclo"], t["interes"]))


def _saldo(timeline, ciclo, producto="BOL-001"):
    t = timeline[(timeline["id_producto"] == producto) & (timeline["ciclo"] == ciclo)]
    return float(t["saldo"].iloc[0])


BASE = ("2026-07-01", "BOL-001", "Apertura", 10_000_000, 9.5)


class TestCiclos(unittest.TestCase):
    """Criterio 6: mismo corte del día 17 en gastos, renta fija y variable."""

    def test_cycle_of(self):
        self.assertEqual(inv.cycle_of("2026-11-16"), "2026-10")
        self.assertEqual(inv.cycle_of("2026-11-17"), "2026-11")
        self.assertEqual(inv.cycle_of("2026-12-31"), "2026-12")
        self.assertEqual(inv.cycle_of("2027-01-05"), "2026-12")
        self.assertEqual(inv.cycle_of("2026-03-16"), "2026-02")   # febrero corto

    def test_assign_cycle_coincide_con_cycle_of(self):
        fechas = pd.Series(pd.date_range("2026-01-01", "2027-03-31", freq="D"))
        esperado = [inv.cycle_of(f) for f in fechas]
        self.assertEqual(inv.assign_cycle(fechas).tolist(), esperado)

    def test_cycle_bounds(self):
        inicio, fin = inv._cycle_bounds("2026-11")
        self.assertEqual(inicio, pd.Timestamp("2026-11-17"))
        self.assertEqual(fin, pd.Timestamp("2026-12-17"))
        # cada fecha cae dentro de los límites de su propio ciclo
        for f in pd.date_range("2026-01-01", "2027-03-31", freq="D"):
            i, e = inv._cycle_bounds(inv.cycle_of(f))
            self.assertTrue(i <= f < e, f)

    def test_cycle_range_sin_huecos(self):
        self.assertEqual(inv.cycle_range("2026-11", "2027-02"),
                         ["2026-11", "2026-12", "2027-01", "2027-02"])
        self.assertEqual(inv.cycle_range("2027-01", "2026-11"), [])

    def test_ledgers_usan_el_mismo_corte(self):
        tx = inv.load_transactions(pd.DataFrame({
            "Fecha": ["2026-11-16", "2026-11-17"], "Ticker": ["VT", "VT"],
            "Tipo": ["Compra", "Compra"], "Cantidad": [1, 1], "Monto Total (USD)": [100, 100]}))
        self.assertEqual(tx["ciclo"].tolist(), ["2026-10", "2026-11"])
        movs = _movs(("2026-11-16", "X", "Apertura", 1, 9), ("2026-11-17", "X", "Aporte", 1, None))
        self.assertEqual(movs["ciclo"].tolist(), ["2026-10", "2026-11"])


class TestRentaFijaSinRetroactividad(unittest.TestCase):

    def setUp(self):
        self.base = inv.build_fixed_timeline(_movs(BASE), CICLOS)

    def test_criterio_1_aporte_no_cambia_ciclos_anteriores(self):
        tl = inv.build_fixed_timeline(
            _movs(BASE, ("2026-12-05", "BOL-001", "Aporte", 10_000_000, None)), CICLOS)
        antes, despues = _interes(self.base), _interes(tl)
        # El aporte del 5-dic cae en el ciclo 2026-11 (17-nov a 16-dic)
        for ciclo in ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]:
            self.assertAlmostEqual(antes[ciclo], despues[ciclo], places=6, msg=ciclo)

        s = _saldo(self.base, "2026-10")
        r = _r(9.5)
        esperado = s * r * 18 / 30 + (s + 10_000_000) * r * 12 / 30   # 17-nov→5-dic, 5-dic→17-dic
        self.assertAlmostEqual(despues["2026-11"], esperado, places=4)
        # el capital aportado no es interés
        self.assertLess(despues["2026-11"], 200_000)

    def test_criterio_2_cambio_de_tasa_solo_desde_su_fecha(self):
        tl = inv.build_fixed_timeline(
            _movs(BASE, ("2026-12-10", "BOL-001", "CambioTasa", 0, 9.0)), CICLOS)
        antes, despues = _interes(self.base), _interes(tl)
        for ciclo in ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]:
            self.assertAlmostEqual(antes[ciclo], despues[ciclo], places=6, msg=ciclo)

        s = _saldo(self.base, "2026-10")
        esperado = s * _r(9.5) * 23 / 30 + s * _r(9.0) * 7 / 30      # 17-nov→10-dic, 10-dic→17-dic
        self.assertAlmostEqual(despues["2026-11"], esperado, places=4)

        s11 = _saldo(tl, "2026-11")
        self.assertAlmostEqual(despues["2026-12"], s11 * _r(9.0), places=4)

    def test_criterio_3_retiro_reduce_saldo_desde_su_fecha(self):
        tl = inv.build_fixed_timeline(
            _movs(BASE, ("2026-10-01", "BOL-001", "Retiro", 3_000_000, None)), CICLOS)
        antes, despues = _interes(self.base), _interes(tl)
        # el retiro del 1-oct cae en el ciclo 2026-09
        for ciclo in ["2026-06", "2026-07", "2026-08"]:
            self.assertAlmostEqual(antes[ciclo], despues[ciclo], places=6, msg=ciclo)
        self.assertTrue(all(v >= 0 for v in despues.values()))

        s = _saldo(self.base, "2026-08")
        r = _r(9.5)
        esperado = s * r * 14 / 30 + (s - 3_000_000) * r * 16 / 30   # 17-sep→1-oct, 1-oct→17-oct
        self.assertAlmostEqual(despues["2026-09"], esperado, places=4)

        fila = tl[tl["ciclo"] == "2026-09"].iloc[0]
        self.assertAlmostEqual(fila["capital"], 7_000_000)

    def test_retiro_mayor_al_saldo_se_limita(self):
        tl = inv.build_fixed_timeline(
            _movs(BASE, ("2026-10-01", "BOL-001", "Retiro", 99_000_000, None)), CICLOS)
        self.assertTrue((tl["saldo"] >= -1e-9).all())
        self.assertTrue((tl["interes"] >= 0).all())

    def test_vencimiento_corta_el_interes_y_paga_el_saldo(self):
        tl = inv.build_fixed_timeline(
            _movs(BASE, ("2026-11-27", "BOL-001", "Vencimiento", 0, None)), CICLOS)
        s = _saldo(self.base, "2026-10")
        fila = tl[tl["ciclo"] == "2026-11"].iloc[0]
        self.assertAlmostEqual(fila["interes"], s * _r(9.5) * 10 / 30, places=4)
        self.assertFalse(fila["activo"])
        self.assertEqual(fila["saldo"], 0.0)
        self.assertTrue((tl[tl["ciclo"] > "2026-11"]["interes"] == 0).all())

    def test_identidad_saldo_flujo_interes(self):
        """saldo_fin − saldo_inicio − flujo_neto = interés, en todos los ciclos."""
        tl = inv.build_fixed_timeline(_movs(
            BASE,
            ("2026-08-20", "BOL-001", "Aporte", 5_000_000, None),
            ("2026-10-01", "BOL-001", "Retiro", 2_000_000, None),
            ("2026-11-03", "BOL-001", "CambioTasa", 0, 8.0),
            ("2026-12-20", "BOL-001", "Vencimiento", 0, None)), CICLOS)
        saldo_anterior = 0.0
        for fila in tl.itertuples():
            self.assertAlmostEqual(fila.saldo - saldo_anterior - fila.flujo_neto, fila.interes,
                                   places=4, msg=fila.ciclo)
            saldo_anterior = fila.saldo


class TestEquivalencia(unittest.TestCase):
    """Criterio 4: con solo aperturas, mismo resultado que el cálculo anterior
    (la fórmula de antes, con los límites de ciclo nuevos)."""

    FOTO = [("CDT-001", 15_627_149, 8.05, "2026-06-27", "2026-12-27"),
            ("ALC-001", 10_000_000, 9.75, "2026-09-21", "2028-09-21"),
            ("BOL-001", 10_000_000, 9.5, "2026-07-01", None)]

    @staticmethod
    def _legacy(fixed_df, ciclos):
        """Copia del compute_fixed_income_cycle_returns anterior al historial."""
        out = {c: 0.0 for c in ciclos}
        for _, prod in fixed_df.iterrows():
            r_m = (1 + prod["tea"]) ** (1 / 12) - 1
            saldo = prod["capital_invertido"]
            for ciclo in sorted(ciclos):
                inicio, fin = inv._cycle_bounds(ciclo)
                if prod["fecha_apertura"] >= fin:
                    continue
                if pd.notna(prod["fecha_vencimiento"]) and prod["fecha_vencimiento"] <= inicio:
                    continue
                desde = max(inicio, prod["fecha_apertura"])
                hasta = fin if pd.isna(prod["fecha_vencimiento"]) else min(fin, prod["fecha_vencimiento"])
                if hasta <= desde:
                    continue
                interes = saldo * r_m * (hasta - desde).days / (fin - inicio).days
                out[ciclo] += interes
                saldo += interes
        return out

    def _vencimientos(self, foto):
        return foto.dropna(subset=["fecha_vencimiento"]).set_index("id_producto")["fecha_vencimiento"].to_dict()

    def _comparar(self, timeline, foto):
        nuevo = inv.compute_fixed_income_cycle_returns(timeline, CICLOS)
        viejo = self._legacy(foto, CICLOS)
        for fila in nuevo.itertuples():
            self.assertAlmostEqual(fila.interes_renta_fija, viejo[fila.ciclo], places=4, msg=fila.ciclo)

    def test_modo_degradado_desde_la_foto(self):
        foto = _foto(*self.FOTO)
        tl = inv.build_fixed_timeline(inv.fixed_movements_from_snapshot(foto), CICLOS,
                                      self._vencimientos(foto))
        self._comparar(tl, foto)

    def test_historial_solo_con_aperturas(self):
        foto = _foto(*self.FOTO)
        movs = _movs(*[(a, p, "Apertura", c, tea) for p, c, tea, a, _ in self.FOTO])
        tl = inv.build_fixed_timeline(movs, CICLOS, self._vencimientos(foto))
        self._comparar(tl, foto)

    def test_foto_con_retiro_como_fila_negativa(self):
        """La solución temporal (retiro como fila aparte con capital negativo)
        sigue dando lo mismo que antes en modo degradado."""
        foto = _foto(("BOL-001", 10_000_000, 9.5, "2026-07-01", None),
                     ("BOL-001-R", -3_000_000, 9.5, "2026-10-01", None))
        tl = inv.build_fixed_timeline(inv.fixed_movements_from_snapshot(foto), CICLOS)
        self._comparar(tl, foto)


class TestConciliacionYDetalle(unittest.TestCase):

    def setUp(self):
        self.movs = _movs(BASE,
                          ("2026-09-01", "BOL-001", "Aporte", 5_000_000, None),
                          ("2026-12-05", "BOL-001", "Aporte", 5_000_000, None))
        self.tl = inv.build_fixed_timeline(self.movs, CICLOS)

    def test_criterio_7_una_fila_por_producto(self):
        foto = _foto(("BOL-001", 20_000_000, 9.5, "2026-07-01", None))
        fixed = inv.derive_fixed_from_ledger(self.tl, self.movs, foto)
        self.assertEqual(len(fixed), 1)
        fila = fixed.iloc[0]
        self.assertAlmostEqual(fila["capital_invertido"], 20_000_000)
        self.assertGreater(fila["saldo"], 20_000_000)
        self.assertEqual(fila["fecha_apertura"], pd.Timestamp("2026-07-01"))
        self.assertEqual(fila["entidad"], "Banco")
        self.assertTrue(fila["activo"])

    def test_criterio_5_conciliacion_cuadra(self):
        foto = _foto(("BOL-001", 20_000_000, 9.5, "2026-07-01", None))
        fixed = inv.derive_fixed_from_ledger(self.tl, self.movs, foto)
        self.assertTrue(inv.reconcile_fixed(fixed, foto).empty)

    def test_criterio_5_conciliacion_detecta_diferencias(self):
        foto = _foto(("BOL-001", 10_000_000, 9.0, "2026-07-01", None),
                     ("CDT-009", 1_000_000, 8.0, "2026-07-01", None))
        fixed = inv.derive_fixed_from_ledger(self.tl, self.movs, foto)
        reconc = inv.reconcile_fixed(fixed, foto)
        campos = set(zip(reconc["producto"], reconc["campo"]))
        self.assertEqual(campos, {("BOL-001", "capital (COP)"), ("BOL-001", "TEA (%)"),
                                  ("CDT-009", "producto")})
        cap = reconc[reconc["campo"] == "capital (COP)"].iloc[0]
        self.assertAlmostEqual(cap["diferencia"], 10_000_000)

    def test_conciliacion_ignora_vencidos(self):
        movs = _movs(BASE, ("2026-11-01", "BOL-001", "Vencimiento", 0, None))
        tl = inv.build_fixed_timeline(movs, CICLOS)
        foto = _foto(("BOL-001", 10_000_000, 9.5, "2026-07-01", "2026-11-01"))
        fixed = inv.derive_fixed_from_ledger(tl, movs, foto)
        self.assertFalse(fixed.iloc[0]["activo"])
        self.assertTrue(inv.reconcile_fixed(fixed, foto).empty)

    def test_load_fixed_movements_valida(self):
        with self.assertRaises(ValueError):
            inv.load_fixed_movements(pd.DataFrame({"Fecha": ["2026-07-01"], "Producto": ["X"]}))
        with self.assertRaises(ValueError):
            _movs(("2026-07-01", "X", "Apertura", 1_000, None))


class TestPreciosPorCiclo(unittest.TestCase):
    """El cierre que representa cada ciclo con barras diarias y corte del 17."""

    # 2026-12-12/13 es fin de semana: no hay barra
    HIST = pd.DataFrame({"simbolo": ["VT"] * 6,
                         "fecha": pd.to_datetime(["2026-11-13", "2026-11-16", "2026-11-17",
                                                  "2026-12-11", "2026-12-14", "2026-12-18"]),
                         "precio": [100.0, 101.0, 102.0, 110.0, 111.0, 120.0]})

    def _precio(self, ciclo, hist=None):
        return inv._asof_price(self.HIST if hist is None else hist, ciclo)

    def test_ciclo_cerrado_usa_cierre_del_16(self):
        # 2026-10 = 17-oct a 16-nov: el cierre del 16-nov, no el del 17
        self.assertEqual(self._precio("2026-10"), 101.0)

    def test_dia_16_sin_bolsa_usa_ultimo_habil(self):
        # 2026-11 = 17-nov a 16-dic: el 16 no tiene barra, se toma el 14-dic
        sin_16 = self.HIST[self.HIST["fecha"] != pd.Timestamp("2026-12-16")]
        self.assertEqual(self._precio("2026-11", sin_16), 111.0)

    def test_ciclo_en_curso_usa_ultimo_cierre(self):
        # 2026-12 arrancó el 17-dic: la barra de hoy (18-dic) es su precio
        self.assertEqual(self._precio("2026-12"), 120.0)

    def test_ciclo_sin_barras_previas(self):
        self.assertIsNone(self._precio("2026-09"))

    def test_serie_por_ciclo_ordena_lo_que_llega_desordenado(self):
        # Twelve Data entrega de la más reciente a la más antigua
        tl = pd.DataFrame({"id_posicion": "VT", "ciclo": ["2026-10", "2026-11", "2026-12"]})
        serie = inv.build_variable_price_series(tl, ["2026-10", "2026-11", "2026-12"],
                                                self.HIST.iloc[::-1], {})
        self.assertEqual(serie["precio"].tolist(), [101.0, 111.0, 120.0])


class TestRentaVariableLedger(unittest.TestCase):

    def test_identidad_contable(self):
        """valor de mercado + efectivo − aportes netos = recaudo acumulado."""
        tx = inv.load_transactions(pd.DataFrame({
            "Fecha": ["2026-07-10", "2026-07-27", "2026-08-25", "2026-09-04", "2026-09-20"],
            "Ticker": [None, "VT", "VT", "VT", None],
            "Tipo": ["Aporte", "Compra", "Venta", "Dividendo", "Aporte"],
            "Cantidad": [None, 4, 1, None, None],
            "Monto Total (USD)": [1000, 600, 160, 2, 300]}))
        ciclos = inv.cycle_range(tx["ciclo"].min(), tx["ciclo"].max())
        tl = inv.build_position_timeline(tx, ciclos)
        cash = inv.build_cash_timeline(tx, ciclos)
        precios = pd.DataFrame({"id_posicion": "VT", "ciclo": ciclos,
                                "precio": [150.0 + 5 * i for i in range(len(ciclos))]})
        vacio = pd.DataFrame(columns=["id_producto", "ciclo", "capital", "saldo", "tea",
                                      "interes", "flujo_neto", "activo"])
        cyc = inv.build_investment_cycle_summary(vacio, tl, precios, ciclos, {}, cash)
        identidad = (cyc["valor_fin_ciclo_variable"] + cyc["efectivo_variable"]
                     - cyc["aportes_netos_variable"] - cyc["retorno_acumulado_variable"])
        for v in identidad:
            self.assertAlmostEqual(v, 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
