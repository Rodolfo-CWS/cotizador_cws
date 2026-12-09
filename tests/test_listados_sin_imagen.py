import sys
import types
import pytest
from datetime import datetime

if "weasyprint" not in sys.modules:
    try:
        import weasyprint  # noqa: F401
    except Exception:
        sys.modules["weasyprint"] = types.ModuleType("weasyprint")

import app as app_module  # noqa: F401
from supabase_manager import SupabaseManager, _sin_datauri


class FakeCursor:
    def __init__(self, total=2, rows=None):
        self.total = total
        self.rows = rows or []
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return {'total': self.total}

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakePgConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


class FakeSupabaseResponse:
    def __init__(self, data, count=0):
        self.data = data
        self.count = count


class FakeQueryBuilder:
    def __init__(self, data=None, count=0):
        self.data = data or []
        self.count = count
        self.select_args = None
        self.select_kwargs = None
        self.eq_calls = []
        self.or_calls = []
        self.order_calls = []
        self.range_args = None
        self.table_name = None

    def select(self, *args, **kwargs):
        self.select_args = args[0] if args else '*'
        self.select_kwargs = kwargs
        return self

    def eq(self, column, value):
        self.eq_calls.append((column, value))
        return self

    def or_(self, filter_string):
        self.or_calls.append(filter_string)
        return self

    def order(self, column, desc=False):
        self.order_calls.append((column, desc))
        return self

    def range(self, start, end):
        self.range_args = (start, end)
        return self

    def execute(self):
        return FakeSupabaseResponse(self.data, self.count)


class FakeSupabaseClient:
    def __init__(self, builders):
        self.builders = list(builders)

    def table(self, name):
        b = self.builders.pop(0)
        b.table_name = name
        return b


def crear_manager_pg(row):
    m = SupabaseManager.__new__(SupabaseManager)
    m.modo_offline = False
    m.supabase_url = "http://fake"
    m.supabase_key = "fake"
    cursor = FakeCursor(total=1, rows=[row])
    m.pg_connection = FakePgConnection(cursor)
    m.supabase_client = None
    return m, cursor


def test_pg_sin_imagen_usa_jsonb_removal():
    row = {
        'id': '1',
        'numero_cotizacion': 'COT-1',
        'datos_generales': {'proyecto': 'P'},
        'items': [],
        'revision': '1',
        'fecha_creacion': datetime(2024, 1, 1),
        'timestamp': '2024-01-01T00:00:00',
        'usuario': 'u',
        'observaciones': 'obs',
        'company_id': 'c1'
    }
    m, cursor = crear_manager_pg(row)
    res = m._buscar_cotizaciones_supabase(
        query="", page=2, per_page=50, company_id="c1", incluir_imagen=False
    )
    sql_search = cursor.executed[1][0]
    assert "#-" in sql_search
    assert "imagenReferencia,dataUri" in sql_search
    assert "AS datos_generales" in sql_search
    params_search = cursor.executed[1][1]
    assert params_search[-2:] == (50, 50)  # per_page, offset
    assert res["page"] == 2
    assert res["per_page"] == 50
    assert res["modo"] == "online"

    cursor.executed.clear()
    res2 = m._buscar_cotizaciones_supabase(
        query="", page=1, per_page=20, company_id=None, incluir_imagen=True
    )
    sql_search2 = cursor.executed[1][0]
    assert "#-" not in sql_search2


def test_sdk_sin_imagen_reconstruye_datos():
    row_data = {
        'id': '1',
        'numero_cotizacion': 'COT-1',
        'items': [],
        'revision': '1',
        'fecha_creacion': '2024-01-01T00:00:00',
        'timestamp': '2024-01-01T00:00:00',
        'usuario': 'u',
        'observaciones': 'obs',
        'company_id': 'c1',
        'dg_proyecto': 'Proyecto X',
        'dg_cliente': 'Cliente Y',
        'dg_vendedor': 'Vendedor Z',
        'dg_numeroCotizacion': 'COT-1',
        'dg_revision': '1',
        'dg_contacto': 'Contacto',
        'dg_atencionA': 'Atencion',
        'dg_condiciones': 'Cond',
        'dg_textoIntroductorio': 'Intro',
        'dg_actualizacionRevision': 'act',
        'dg_comentariosInternos': 'com',
        'dg_fecha': '2024-01-01',
        'dg_tipo': 'tipo',
        'dg_imageDebug': 'debug',
        'dg_validez': 'val',
        'dg_img_url': 'http://img',
        'dg_img_nombre': 'a.png',
        'dg_img_mime_type': 'image/png',
        'dg_img_tamano_bytes': 123
    }
    data_builder = FakeQueryBuilder(data=[row_data], count=1)
    count_builder = FakeQueryBuilder(data=[], count=1)
    client = FakeSupabaseClient([data_builder, count_builder])

    m = SupabaseManager.__new__(SupabaseManager)
    m.modo_offline = False
    m.supabase_url = "http://fake"
    m.supabase_key = "fake"
    m.pg_connection = None
    m.supabase_client = client

    res = m._buscar_cotizaciones_sdk(
        query="", page=1, per_page=20, company_id="c1", incluir_imagen=False
    )

    # Data query select string
    assert data_builder.select_args is not None
    assert "dg_cliente:datos_generales->cliente" in data_builder.select_args
    assert data_builder.select_args != '*'
    # Count query
    assert count_builder.select_args == 'id'
    assert count_builder.select_kwargs == {'count': 'exact', 'head': True}
    assert ('company_id', 'c1') in count_builder.eq_calls

    # Reconstructed datosGenerales
    cot = res["resultados"][0]
    dg = cot["datosGenerales"]
    assert "imagenReferencia" in dg
    assert "dataUri" not in dg["imagenReferencia"]
    assert dg["cliente"] == 'Cliente Y'
    assert dg["imagenReferencia"]["tamano_bytes"] == 123

    # With incluir_imagen=True uses select('*')
    row_full = {
        'id': '1',
        'numero_cotizacion': 'COT-1',
        'items': [],
        'revision': '1',
        'fecha_creacion': '2024-01-01T00:00:00',
        'timestamp': '2024-01-01T00:00:00',
        'usuario': 'u',
        'observaciones': 'obs',
        'company_id': 'c1',
        'datos_generales': {'imagenReferencia': {'dataUri': 'base64', 'url': 'u'}}
    }
    data_builder2 = FakeQueryBuilder(data=[row_full], count=1)
    count_builder2 = FakeQueryBuilder(data=[], count=1)
    client2 = FakeSupabaseClient([data_builder2, count_builder2])
    m.supabase_client = client2
    res2 = m._buscar_cotizaciones_sdk(
        query="", page=1, per_page=20, company_id=None, incluir_imagen=True
    )
    assert data_builder2.select_args == '*'
    assert res2["resultados"][0]["datosGenerales"] == {'imagenReferencia': {'dataUri': 'base64', 'url': 'u'}}


def test_offline_sin_imagen_no_muta_original():
    m = SupabaseManager.__new__(SupabaseManager)
    m.modo_offline = False
    m.supabase_url = "http://fake"
    m.supabase_key = "fake"
    m.pg_connection = None
    m.supabase_client = None

    datos_original = {
        "cliente": "Cliente",
        "imagenReferencia": {"url": "u", "dataUri": "base64", "nombre": "n", "mime_type": "m", "tamano_bytes": 5}
    }
    data = {"cotizaciones": [{"numeroCotizacion": "C", "timestamp": 1, "company_id": "c1", "datosGenerales": datos_original}]}
    m._cargar_datos_offline = lambda: data

    res = m._buscar_cotizaciones_offline(query="", page=1, per_page=10, company_id=None, incluir_imagen=False)
    resultado = res["resultados"][0]
    assert resultado["datosGenerales"]["imagenReferencia"].get("dataUri") is None
    # Original no mutado
    assert data["cotizaciones"][0]["datosGenerales"]["imagenReferencia"]["dataUri"] == "base64"


def test_sin_datauri_unit():
    # no dict
    assert _sin_datauri("no-dict") == "no-dict"
    # sin imagenReferencia
    d = {"cliente": "X"}
    assert _sin_datauri(d) == d
    # con imagenReferencia sin dataUri -> copia (no debe mutar)
    d2 = {"cliente": "X", "imagenReferencia": {"url": "u"}}
    copia = _sin_datauri(d2)
    assert copia is not d2
    assert copia["imagenReferencia"] is not d2["imagenReferencia"]
    assert "dataUri" not in copia["imagenReferencia"]
    # con dataUri -> se elimina
    d3 = {"imagenReferencia": {"url": "u", "dataUri": "base64"}}
    copia3 = _sin_datauri(d3)
    assert "dataUri" not in copia3["imagenReferencia"]


def test_obtener_cotizacion_sdk_conserva_datauri():
    row = {
        'id': '1',
        'numero_cotizacion': 'COT-1',
        'datos_generales': {'imagenReferencia': {'dataUri': 'base64', 'url': 'u'}},
        'items': [],
        'revision': '1',
        'fecha_creacion': '2024-01-01T00:00:00',
        'timestamp': '2024-01-01T00:00:00',
        'usuario': 'u',
        'observaciones': 'obs',
        'company_id': 'c1'
    }
    builder = FakeQueryBuilder(data=[row], count=1)
    client = FakeSupabaseClient([builder])
    m = SupabaseManager.__new__(SupabaseManager)
    m.modo_offline = False
    m.supabase_url = "http://fake"
    m.supabase_key = "fake"
    m.pg_connection = None
    m.supabase_client = client

    resultado = m._obtener_cotizacion_sdk("COT-1")
    assert builder.select_args == '*'
    assert resultado["item"]["datosGenerales"]["imagenReferencia"]["dataUri"] == "base64"


def test_buscar_cotizaciones_normaliza_paginacion():
    m = SupabaseManager.__new__(SupabaseManager)
    m.modo_offline = True
    m.supabase_url = "http://fake"
    m.supabase_key = "fake"
    m.pg_connection = None
    m.supabase_client = None

    called = {}
    def fake_offline(query, page, per_page, company_id=None, incluir_imagen=False):
        called['page'] = page
        called['per_page'] = per_page
        return {'page': page, 'per_page': per_page}

    m._buscar_cotizaciones_offline = fake_offline
    res = m.buscar_cotizaciones(query="", page=0, per_page=0, company_id=None)
    assert called['page'] == 1
    assert called['per_page'] == 20  # 0 -> valor por defecto
    assert res == {'page': 1, 'per_page': 20}
