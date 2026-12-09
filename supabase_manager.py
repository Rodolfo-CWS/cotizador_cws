#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SUPABASE MANAGER - REEMPLAZO DE DATABASE MANAGER
===============================================

Administrador de base de datos usando Supabase PostgreSQL en lugar de MongoDB.
Mantiene la misma API que DatabaseManager para compatibilidad con el código existente.

Características:
- Conectividad robusta a PostgreSQL/Supabase
- Fallback automático a JSON offline si falla la conexión
- APIs idénticas a DatabaseManager
- Almacenamiento de PDFs como BLOB en base de datos
- Búsquedas optimizadas con índices PostgreSQL
"""

import json
import os
import sys
import time
import re
import unicodedata
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional, Tuple
import psycopg2
from psycopg2.extras import Json, RealDictCursor
from supabase import create_client, Client
from dotenv import load_dotenv

# Cargar variables de entorno
load_dotenv()

def safe_str(value, default=""):
    """Convierte valor a string de forma segura y simple"""
    if value is None:
        return default
    return str(value).strip()


def _row_to_dict(row, colnames=None):
    """Fila de psycopg2 → dict, sea tupla o RealDictRow. Ver cotizador.db_rows."""
    from cotizador.db_rows import row_to_dict
    return row_to_dict(row, colnames)


def _row_scalar(row):
    """Primer valor de una fila. RealDictCursor no acepta row[0]."""
    from cotizador.db_rows import row_scalar
    return row_scalar(row)


# Mismo centinela que la política RLS cuando el GUC no está definido.
RLS_DENY_COMPANY_ID = "00000000-0000-0000-0000-000000000000"

# Expresión SQL para datos_generales sin dataUri (reducción de egress)
_DG_SIN_DATAURI_SQL = "(datos_generales #- '{imagenReferencia,dataUri}')"
# Llaves conocidas de datos_generales para listados (sin imagenReferencia)
_DG_KEYS_LISTADO = ("proyecto","cliente","vendedor","numeroCotizacion","revision","contacto","atencionA","condiciones","textoIntroductorio","actualizacionRevision","comentariosInternos","fecha","tipo","imageDebug","validez")
# Sub-llaves de imagenReferencia que se conservan en listados
_IMG_REF_KEYS_LISTADO = ("url","nombre","mime_type","tamano_bytes")

def _sin_datauri(datos_generales):
    """Devuelve datos_generales sin dataUri en imagenReferencia si existe."""
    if not isinstance(datos_generales, dict):
        return datos_generales
    img_ref = datos_generales.get("imagenReferencia")
    if not isinstance(img_ref, dict):
        return datos_generales
    copia = dict(datos_generales)
    copia["imagenReferencia"] = {k: v for k, v in img_ref.items() if k != "dataUri"}
    return copia


def _company_ids_iguales(a, b) -> bool:
    """True solo si ambos ids existen y son el mismo tenant."""
    if not a or not b:
        return False
    return str(a) == str(b)

class SupabaseManager:
    """
    Administrador de Supabase PostgreSQL que reemplaza DatabaseManager de MongoDB
    """
    
    def __init__(self):
        # Configuración Supabase
        self.supabase_url = os.getenv('SUPABASE_URL')
        self.supabase_key = os.getenv('SUPABASE_ANON_KEY') 
        self.database_url = os.getenv('DATABASE_URL')
        
        # Cliente Supabase (para APIs automáticas)
        self.supabase_client: Optional[Client] = None
        
        # Conexión PostgreSQL directa (para operaciones complejas)
        self.pg_connection = None
        
        # Control de estado
        self.modo_offline = True
        self.postgresql_disponible = False  # Control específico de PostgreSQL
        self.ultima_conexion = None
        self.estado_anterior = None  # Para detectar cambios de estado
        self.callbacks_cambio_estado = []  # Callbacks para cambios online/offline
        
        # Archivo JSON para fallback offline
        self.archivo_offline = os.path.join(os.getcwd(), "cotizaciones_offline.json")
        
        # Inicializar conexión
        self._inicializar_conexion()
    
    def _inicializar_conexion(self):
        """Inicializar conexión a Supabase"""
        print("[SUPABASE] Inicializando conexion...")
        
        # Debug de variables de entorno
        service_key = os.getenv('SUPABASE_SERVICE_KEY')
        print(f"[SUPABASE] Variables disponibles:")
        print(f"   SUPABASE_URL: {'Configurada' if self.supabase_url else 'Faltante'}")
        print(f"   SUPABASE_ANON_KEY: {'Configurada' if self.supabase_key else 'Faltante'}")
        print(f"   SUPABASE_SERVICE_KEY: {'Configurada' if service_key else '⚠️  FALTANTE - Requerida para escritura'}")
        print(f"   DATABASE_URL: {'Configurada' if self.database_url else 'Faltante'}")
        
        # Validar configuración
        if not self.supabase_url or not self.database_url:
            print("[SUPABASE] Variables de entorno faltantes - modo offline")
            print("   Necesitas: SUPABASE_URL, DATABASE_URL")
            self.modo_offline = True
            return
        
        # Advertir sobre SERVICE_KEY faltante (crítico para escritura en producción)
        if not service_key:
            print("[SUPABASE] ⚠️  ADVERTENCIA: SUPABASE_SERVICE_KEY no configurada")
            print("[SUPABASE] ⚠️  Esto puede causar fallos de escritura en producción")
            print("[SUPABASE] ⚠️  ANON_KEY tiene permisos limitados por RLS")
        
        try:
            # Cliente Supabase (APIs automáticas)
            if self.supabase_key:
                try:
                    # Crear cliente Supabase
                    self.supabase_client = create_client(self.supabase_url, self.supabase_key)
                    print("[SUPABASE] Cliente Supabase inicializado")
                except Exception as supabase_error:
                    print(f"[SUPABASE] Warning - Cliente Supabase falló: {supabase_error}")
                    self.supabase_client = None
            
            # Conexión PostgreSQL directa
            print(f"[SUPABASE] Intentando conexión PostgreSQL...")
            print(f"[SUPABASE] DATABASE_URL (primeros 50 chars): {self.database_url[:50]}...")
            
            self.pg_connection = psycopg2.connect(
                self.database_url,
                cursor_factory=RealDictCursor,
                connect_timeout=10,
                application_name="Sifra_Cotizador"
            )
            
            print(f"[SUPABASE] Conexión PostgreSQL establecida")
            
            # Test de conexión
            cursor = self.pg_connection.cursor()
            cursor.execute("SELECT 1 as test;")
            result = cursor.fetchone()
            cursor.close()
            
            if result['test'] == 1:
                # Detectar cambio de estado (offline → online)
                estado_cambio = self.modo_offline and (self.estado_anterior != "online")
                
                self.postgresql_disponible = True
                self.modo_offline = False
                self.ultima_conexion = datetime.now()
                print("[SUPABASE] Conectado a PostgreSQL exitosamente")
                print(f"[SUPABASE] URL: {self.supabase_url}")
                
                # Notificar cambio de estado si es necesario
                if estado_cambio:
                    print("[ESTADO_CAMBIO] Supabase RECUPERADO - offline -> online")
                    self._notificar_cambio_estado("offline", "online")
                
                self.estado_anterior = "online"

                # Asegurar que la tabla de contadores atómicos existe (Fix #1 - Race Condition)
                try:
                    self._ensure_counter_table()
                except Exception as counter_error:
                    print(f"[SUPABASE] Advertencia - No se pudo crear/verificar cotizacion_counters: {counter_error}")

                # Sincronizar contadores con cotizaciones existentes (Fix #4 - Counter Drift)
                try:
                    self._sincronizar_contadores()
                except Exception as sync_error:
                    print(f"[SUPABASE] Advertencia - No se pudo sincronizar contadores: {sync_error}")

                # Test adicional: verificar si existen las tablas
                try:
                    cursor = self.pg_connection.cursor()
                    cursor.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public';")
                    tablas = cursor.fetchall()
                    cursor.close()
                    print(f"[SUPABASE] Tablas disponibles: {[t['table_name'] for t in tablas]}")
                except Exception as table_error:
                    print(f"[SUPABASE] Error verificando tablas: {table_error}")
                    
            else:
                raise Exception("Test de conexión falló")
                
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SUPABASE] Error conectando: {error_msg}")
            print("[SUPABASE] PostgreSQL falló - evaluando SDK REST...")
            
            # IMPORTANTE: PostgreSQL puede fallar, pero SDK REST aún puede funcionar
            # NO activar modo offline permanente solo por fallo PostgreSQL
            print("[SUPABASE] PostgreSQL falló, pero SDK REST puede seguir funcionando")
            print("[SUPABASE] Manteniendo disponibilidad de SDK REST para operaciones")
            
            # Solo marcar PostgreSQL como no disponible, no todo el sistema offline
            self.postgresql_disponible = False
            
            # Detectar cambio de estado (online → offline)
            estado_cambio = not self.modo_offline and (self.estado_anterior == "online")
            
            # CRÍTICO: Si SDK REST está disponible, mantener sistema ONLINE
            if self.supabase_client:
                print("[SUPABASE] SDK REST disponible - MANTENIENDO SISTEMA ONLINE")
                self.modo_offline = False  # ¡CLAVE! No activar modo offline si SDK REST funciona
            else:
                print("[SUPABASE] SDK REST no disponible - activando modo offline")
                self.modo_offline = True
            
            # Notificar cambio de estado si es necesario
            if estado_cambio:
                print("[ESTADO_CAMBIO] Supabase PERDIDO - online -> offline")
                self._notificar_cambio_estado("online", "offline")
            
            self.estado_anterior = "offline"
            
            if self.pg_connection:
                try:
                    self.pg_connection.close()
                except:
                    pass
                self.pg_connection = None
    
    def _reconectar_si_es_necesario(self) -> bool:
        """Intentar reconectar si estamos offline"""
        if not self.modo_offline:
            return True
        
        print("[SUPABASE] Intentando reconexion...")
        self._inicializar_conexion()
        return not self.modo_offline
    
    def _ejecutar_con_reintentos(self, operacion, max_reintentos=3, descripcion="operación"):
        """
        Ejecutar operación de base de datos con reintentos automáticos para errores SSL
        
        Args:
            operacion: Función que ejecuta la operación
            max_reintentos: Número máximo de reintentos
            descripcion: Descripción de la operación para logs
            
        Returns:
            Resultado de la operación o None si fallan todos los reintentos
        """
        ultimo_error = None
        
        for intento in range(max_reintentos + 1):
            try:
                # Verificar conexión antes de cada intento
                if not self._verificar_conexion_activa():
                    if intento < max_reintentos:
                        print(f"[REINTENTOS] Intento {intento + 1}/{max_reintentos + 1}: Reconectando para {descripcion}")
                        continue
                    else:
                        print(f"[REINTENTOS] {descripcion} FALLO: Sin conexión después de {max_reintentos} reintentos")
                        self.modo_offline = True
                        return None
                
                # Ejecutar operación
                print(f"[REINTENTOS] Ejecutando {descripcion} (intento {intento + 1})")
                resultado = operacion()
                
                if intento > 0:
                    print(f"[REINTENTOS] {descripcion} ÉXITO en intento {intento + 1}")
                    
                return resultado
                
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                error_msg = str(e).lower()
                ultimo_error = e
                
                if 'ssl connection has been closed' in error_msg or 'connection closed' in error_msg:
                    print(f"[REINTENTOS] Intento {intento + 1}: Error SSL - {str(e)}")
                    
                    # Cerrar conexión problemática
                    if self.pg_connection:
                        try:
                            self.pg_connection.close()
                        except:
                            pass
                        self.pg_connection = None
                    
                    if intento < max_reintentos:
                        import time
                        tiempo_espera = (intento + 1) * 2  # Backoff exponencial: 2s, 4s, 6s
                        print(f"[REINTENTOS] Esperando {tiempo_espera}s antes del siguiente intento...")
                        time.sleep(tiempo_espera)
                        
                        # Intentar reconectar
                        try:
                            self._inicializar_conexion()
                        except Exception as reconect_error:
                            print(f"[REINTENTOS] Error reconectando: {reconect_error}")
                            continue
                    else:
                        print(f"[REINTENTOS] {descripcion} FALLO DEFINITIVO: {str(e)}")
                        self.modo_offline = True
                        break
                else:
                    # Error que no es SSL - no reintentar
                    print(f"[REINTENTOS] {descripcion} error no-SSL: {str(e)}")
                    raise e
                    
            except Exception as e:
                # Otros errores - no reintentar
                print(f"[REINTENTOS] {descripcion} error inesperado: {str(e)}")
                raise e
        
        print(f"[REINTENTOS] {descripcion} FALLO FINAL después de {max_reintentos + 1} intentos")
        if ultimo_error:
            raise ultimo_error
        return None
    
    def _verificar_conexion_activa(self) -> bool:
        """
        Verificar si la conexión PostgreSQL sigue activa y reconectar si es necesario
        Returns: True si la conexión está activa, False si no se pudo establecer
        """
        if self.modo_offline or not self.pg_connection:
            self._reconectar_si_es_necesario()
            # pg_connection debe existir para operaciones PostgreSQL,
            # aunque SDK REST esté disponible (modo_offline=False)
            return self.pg_connection is not None
        
        try:
            # Test ping simple para verificar conexión
            cursor = self.pg_connection.cursor()
            cursor.execute("SELECT 1;")
            result = cursor.fetchone()
            cursor.close()
            
            if not result or result[0] != 1:
                raise Exception("Test ping falló")
            
            return True
            
        except (psycopg2.OperationalError, psycopg2.InterfaceError, Exception) as e:
            print(f"[SUPABASE] Conexión perdida: {safe_str(e)}")
            print("[SUPABASE] Intentando reconexión automática...")
            
            # Cerrar conexión problemática
            if self.pg_connection:
                try:
                    self.pg_connection.close()
                except:
                    pass
                self.pg_connection = None
            
            # Marcar como offline y intentar reconectar
            self.modo_offline = True
            return self._reconectar_si_es_necesario()
    
    def registrar_callback_cambio_estado(self, callback):
        """
        Registrar callback para cambios de estado online/offline
        
        Args:
            callback: Función que recibe (estado_anterior, estado_nuevo)
        """
        if callback not in self.callbacks_cambio_estado:
            self.callbacks_cambio_estado.append(callback)
            print(f"[CALLBACKS] Callback registrado: {callback.__name__ if hasattr(callback, '__name__') else 'función'}")
    
    def _notificar_cambio_estado(self, estado_anterior: str, estado_nuevo: str):
        """Notificar a todos los callbacks sobre cambio de estado"""
        print(f"[CALLBACKS] Notificando cambio: {estado_anterior} -> {estado_nuevo}")
        
        for callback in self.callbacks_cambio_estado:
            try:
                callback(estado_anterior, estado_nuevo)
            except Exception as e:
                print(f"[CALLBACKS] Error ejecutando callback: {e}")
    
    def health_check(self) -> dict:
        """
        Verificar el estado actual de Supabase y detectar cambios
        
        Returns:
            dict: Estado actual con información detallada
        """
        estado_anterior_temp = self.estado_anterior
        
        # Intentar reconectar si estamos offline
        if self.modo_offline:
            self._reconectar_si_es_necesario()
        else:
            # Si estamos online, verificar que la conexión siga activa
            try:
                cursor = self.pg_connection.cursor()
                cursor.execute("SELECT 1;")
                cursor.fetchone()
                cursor.close()
            except:
                print("[HEALTH_CHECK] Conexión perdida, reactivando modo offline")
                estado_cambio = not self.modo_offline
                self.modo_offline = True
                if estado_cambio:
                    self._notificar_cambio_estado("online", "offline")
                self.estado_anterior = "offline"
        
        return {
            "online": not self.modo_offline,
            "estado_actual": "online" if not self.modo_offline else "offline",
            "estado_anterior": estado_anterior_temp,
            "cambio_detectado": estado_anterior_temp != self.estado_anterior,
            "ultima_conexion": self.ultima_conexion.isoformat() if self.ultima_conexion else None,
            "url": self.supabase_url
        }
    
    def _cargar_datos_offline(self) -> Dict:
        """Cargar datos desde archivo JSON offline"""
        try:
            if os.path.exists(self.archivo_offline):
                with open(self.archivo_offline, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return data
            else:
                return {"cotizaciones": []}
        except Exception as e:
            print(f"[OFFLINE] Error cargando JSON: {safe_str(e)}")
            return {"cotizaciones": []}
    
    def _guardar_datos_offline(self, data: Dict) -> bool:
        """Guardar datos en archivo JSON offline"""
        try:
            with open(self.archivo_offline, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2, default=str)
            return True
        except Exception as e:
            print(f"[OFFLINE] Error guardando JSON: {safe_str(e)}")
            return False
    
    def obtener_estadisticas(self) -> Dict:
        """Obtener estadísticas de la base de datos - SISTEMA HÍBRIDO"""
        # SISTEMA HÍBRIDO TRIPLE LAYER:
        # 1. Intentar PostgreSQL directo (más rápido)
        if not self.modo_offline:
            def _operacion_estadisticas():
                """Operación de estadísticas que será ejecutada con reintentos"""
                cursor = self.pg_connection.cursor()
                
                try:
                    # Contar cotizaciones
                    cursor.execute("SELECT COUNT(*) as total FROM cotizaciones;")
                    total = cursor.fetchone()['total']
                    
                    # Contar PDFs
                    cursor.execute("SELECT COUNT(*) as total FROM pdf_storage WHERE pdf_data IS NOT NULL;")
                    pdfs = cursor.fetchone()['total']
                    
                    cursor.close()
                    
                    return {
                        "total_cotizaciones": total,
                        "total_pdfs": pdfs,
                        "modo": "online",
                        "fuente": "Supabase PostgreSQL",
                        "url": self.supabase_url
                    }
                except Exception as e:
                    cursor.close()
                    raise e
            
            # Ejecutar con reintentos automáticos
            resultado = self._ejecutar_con_reintentos(
                _operacion_estadisticas,
                max_reintentos=3,
                descripcion="obtener estadísticas"
            )
            
            if resultado is None:
                # PostgreSQL falló - intentar SDK REST
                print("[ESTADISTICAS] PostgreSQL falló, intentando SDK REST...")
                
                # 2. Fallback a SDK REST (estable)
                if self.supabase_client:
                    try:
                        return self._obtener_estadisticas_sdk()
                    except Exception as sdk_error:
                        print(f"[SDK_REST] Error obteniendo estadísticas: {safe_str(sdk_error)}")
                        print("[SDK_REST] Fallback a modo offline")
                
                # 3. Último recurso: JSON offline
                data = self._cargar_datos_offline()
                cotizaciones = data.get("cotizaciones", [])
                
                return {
                    "total_cotizaciones": len(cotizaciones),
                    "modo": "offline_fallback",
                    "fuente": "JSON local (después de fallos PostgreSQL + SDK)",
                    "archivo": self.archivo_offline
                }
            
            return resultado
        
        # Si modo_offline está activado, intentar SDK antes de JSON
        if self.supabase_client:
            try:
                return self._obtener_estadisticas_sdk()
            except Exception as sdk_error:
                print(f"[SDK_REST] Error obteniendo estadísticas offline: {safe_str(sdk_error)}")
        
        # Último recurso: JSON offline
        data = self._cargar_datos_offline()
        cotizaciones = data.get("cotizaciones", [])
        
        return {
            "total_cotizaciones": len(cotizaciones),
            "modo": "offline",
            "fuente": "JSON local",
            "archivo": self.archivo_offline
        }
    
    def _obtener_estadisticas_sdk(self) -> Dict:
        """Obtener estadísticas usando Supabase SDK REST"""
        try:
            if not self.supabase_client:
                raise Exception("SDK de Supabase no disponible")
            
            # Contar cotizaciones
            response = self.supabase_client.table('cotizaciones').select('id', count='exact', head=True).execute()
            total_cotizaciones = response.count
            
            print(f"[SDK_REST] Estadísticas obtenidas: {total_cotizaciones} cotizaciones")
            
            return {
                "total_cotizaciones": total_cotizaciones,
                "modo": "sdk_rest",
                "fuente": "Supabase SDK REST",
                "url": self.supabase_url
            }
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SDK_REST] Error obteniendo estadísticas: {error_msg}")
            raise e
    
    def guardar_cotizacion(self, datos: Dict, company_id: str = None, solo_insertar: bool = False) -> Dict:
        """
        Guardar cotización en Supabase (online) o JSON (offline)

        `solo_insertar=True` (nueva revisión): inserta sin update, no regenera
        el folio y no cae al JSON offline sobre un folio existente. Una colisión
        con el UNIQUE de `numero_cotizacion` se reporta como `tipo_error=duplicada`
        para que la ruta responda 409 y la revisión previa quede intacta.
        """
        try:
            # Guardar company_id en los datos para la BD
            if company_id:
                datos['company_id'] = company_id

            # Límite de plan (defensa en profundidad; la ruta ya pre-chequea).
            # Solo aplica a cotizaciones simples y si la ruta pasó 'plan'.
            # Una nueva revisión no consume cuota, por lo que se omite.
            if datos.get('tipo') == 'simple' and datos.get('plan') and not solo_insertar:
                from cotizador.plans import get_limit
                max_pdfs = get_limit(datos.get('plan'), 'max_pdfs')
                if max_pdfs is not None:
                    usados = self.contar_pdfs_mes(company_id)
                    if usados >= max_pdfs:
                        return {
                            "success": False,
                            "tipo_error": "plan_limit",
                            "error": f"Alcanzaste el límite de {max_pdfs} PDFs de tu plan.",
                        }

            # FIX ISSUE #1: SIEMPRE priorizar número en datosGenerales.numeroCotizacion
            numero_cotizacion = None

            print(f"[DEBUG_ISSUE1] === INICIO DEBUG GUARDAR_COTIZACION ===")
            print(f"[DEBUG_ISSUE1] datos['numeroCotizacion']: '{datos.get('numeroCotizacion', 'VACIO')}'")
            print(f"[DEBUG_ISSUE1] datos['numeroCotizacionHidden']: '{datos.get('numeroCotizacionHidden', 'VACIO')}'")
            print(f"[DEBUG_ISSUE1] datosGenerales['numeroCotizacion']: '{datos.get('datosGenerales', {}).get('numeroCotizacion', 'VACIO')}'")
            
            # Verificar PRIMERO si hay número en datosGenerales (caso de revisiones)
            if 'datosGenerales' in datos and 'numeroCotizacion' in datos['datosGenerales']:
                if datos['datosGenerales']['numeroCotizacion'] and datos['datosGenerales']['numeroCotizacion'].strip():
                    numero_cotizacion = datos['datosGenerales']['numeroCotizacion']
                    print(f"[REVISIÓN] Usando número de datosGenerales: {numero_cotizacion}")
                    datos['numeroCotizacion'] = numero_cotizacion
            
            # Si no hay en datosGenerales, verificar numeroCotizacionHidden (desde formulario)
            if not numero_cotizacion:
                numero_hidden = datos.get('numeroCotizacionHidden')
                if numero_hidden and numero_hidden.strip():
                    numero_cotizacion = numero_hidden
                    print(f"[REVISIÓN] Usando número de numeroCotizacionHidden: {numero_cotizacion}")
                    datos['numeroCotizacion'] = numero_cotizacion
            
            # Si no hay en Hidden, usar el del nivel raíz
            if not numero_cotizacion:
                numero_cotizacion = datos.get('numeroCotizacion')
            
            if not numero_cotizacion:
                # Extraer datos para análisis
                datos_generales = datos.get('datosGenerales', {})
                revision = datos_generales.get('revision', 1)

                # FIX ISSUE #1: NUNCA generar nuevo número secuencial para revisiones (R2+)
                if isinstance(revision, str):
                    try:
                        revision = int(revision)
                    except (ValueError, TypeError):
                        revision = 1

                if revision > 1:
                    # ES UNA REVISIÓN - ERROR CRÍTICO: no debería llegar aquí sin número
                    error_msg = f"[CRÍTICO] Revisión R{revision} sin número de cotización base. Esto NO debe ocurrir."
                    print(error_msg)
                    return {"success": False, "error": f"Issue #1 - Revisión sin número base: R{revision}"}
                else:
                    # Es una nueva cotización (R1) - generar número consecutivo
                    print("[GUARDAR] Nueva cotización (R1), generando número consecutivo...")

                    # Extraer datos necesarios para generación consecutiva
                    cliente = datos_generales.get('cliente', 'CLIENTE')
                    vendedor = datos_generales.get('vendedor', 'VENDEDOR')
                    proyecto = datos_generales.get('proyecto', 'PROYECTO')

                    print(f"[GUARDAR] Generando consecutivo para: Cliente='{cliente}', Vendedor='{vendedor}', Proyecto='{proyecto}', Rev={revision}")

                    # Código corto de la compañía para el folio (multi-tenant)
                    company_code = self._resolve_company_code(company_id)

                    # Usar el método consecutivo irrepetible solo para NUEVAS cotizaciones
                    numero_cotizacion = self.generar_numero_cotizacion(cliente, vendedor, proyecto, revision, company_code=company_code)
                    datos['numeroCotizacion'] = numero_cotizacion

                    # Actualizar también en datosGenerales para consistencia
                    datos['datosGenerales']['numeroCotizacion'] = numero_cotizacion
                    print(f"[GUARDAR] Número consecutivo generado: {numero_cotizacion}")

                    # Fix #3: Marcar como nueva R1 para reintento en caso de colisión UNIQUE
                    es_nueva_r1 = True
                    cliente_r1 = cliente
                    vendedor_r1 = vendedor
                    proyecto_r1 = proyecto
                    revision_r1 = revision
            else:
                es_nueva_r1 = False

            # No reescribir un folio que ya pertenece a otra compañía.
            # La ruta también lo rechaza; esto cubre cualquier caller que
            # llegue aquí con un número ajeno (el UPDATE es por numero, global).
            if not es_nueva_r1 and numero_cotizacion and self._folio_es_de_otra_compania(
                numero_cotizacion, company_id or datos.get("company_id")
            ):
                print(f"[GUARDAR] Rechazado: '{numero_cotizacion}' no pertenece a la compañía de la petición")
                return {
                    "success": False,
                    "error": "Cotización no encontrada",
                    "tipo_error": "no_encontrada",
                }

            if solo_insertar:
                return self._guardar_cotizacion_solo_insertar(datos)

            print(f"[GUARDAR] Procesando cotización: {numero_cotizacion}")

            # RECALCULAR totales de items desde componentes para garantizar consistencia
            # (misma fórmula que preparar_datos_nueva_revision() y JS calcularCostosItem())
            # Las cotizaciones simples ya traen total = cantidad × precio_unitario.
            items = datos.get('items', [])
            es_simple = (
                datos.get('tipo') == 'simple'
                or datos.get('datosGenerales', {}).get('tipo') == 'simple'
            )
            if isinstance(items, list) and not es_simple:
                for item in items:
                    if isinstance(item, dict):
                        try:
                            # Sumar subtotales de materiales normales
                            mats = item.get('materiales', [])
                            total_mat = sum(
                                float(m.get('subtotal', 0)) if isinstance(m, dict) else 0.0
                                for m in (mats if isinstance(mats, list) else [])
                            )
                            # Sumar subtotales de otros materiales
                            otros = item.get('otrosMateriales', [])
                            total_otr = sum(
                                float(m.get('subtotal', 0)) if isinstance(m, dict) else 0.0
                                for m in (otros if isinstance(otros, list) else [])
                            )
                            # Extraer campos con defaults seguros
                            def _f(v, d=0.0):
                                try: return float(v) if v not in (None, '') else d
                                except (ValueError, TypeError): return d
                            transp = _f(item.get('transporte', 0))
                            inst   = _f(item.get('instalacion', 0))
                            seg    = _f(item.get('seguridad', 0))
                            desc   = _f(item.get('descuento', 0))
                            cant   = _f(item.get('cantidad', 1))
                            if cant <= 0:
                                cant = 1.0
                            # Fórmula completa
                            subtotal_base     = total_mat + total_otr + transp + inst
                            aumento_seguridad = subtotal_base * (seg / 100.0)
                            subtotal_con_seg  = subtotal_base + aumento_seguridad
                            reduccion_desc    = subtotal_con_seg * (desc / 100.0)
                            costo_unidad      = subtotal_con_seg - reduccion_desc
                            total_item        = costo_unidad * cant
                            # Actualizar campos calculados
                            item['costoUnidad'] = round(costo_unidad, 2)
                            item['total']       = round(total_item, 2)
                        except Exception as calc_err:
                            print(f"[GUARDAR] Error recalculando total de item: {calc_err}")

            # Fix #3: Reintento con regeneración de número en caso de colisión UNIQUE
            MAX_RETRIES = 3
            for intento in range(MAX_RETRIES):
                if intento > 0:
                    print(f"[GUARDAR] REINTENTO {intento}/{MAX_RETRIES-1} tras colisión de número...")
                    # Solo regenerar número para nuevas R1 (no para revisiones)
                    if es_nueva_r1:
                        numero_cotizacion = self.generar_numero_cotizacion(cliente_r1, vendedor_r1, proyecto_r1, revision_r1, company_code=company_code)
                        datos['numeroCotizacion'] = numero_cotizacion
                        datos['datosGenerales']['numeroCotizacion'] = numero_cotizacion
                        print(f"[GUARDAR] Número regenerado en reintento: {numero_cotizacion}")
                    else:
                        # Para revisiones, no podemos regenerar — fallar inmediatamente
                        print("[GUARDAR] Colisión en revisión, no se puede regenerar número")
                        break

                # SISTEMA HÍBRIDO TRIPLE LAYER (REORDENADO PARA ESTABILIDAD):
                # 1. PRIORIDAD: SDK REST de Supabase (funciona independiente de PostgreSQL)
                if self.supabase_client:
                    print(f"[HIBRIDO] PRIORIDAD 1 (intento {intento+1}/{MAX_RETRIES}): Intentando SDK REST de Supabase...")
                    resultado_sdk = self._guardar_cotizacion_sdk(datos)

                    # Verificar si SDK REST realmente funcionó
                    if resultado_sdk.get('success'):
                        print("[HIBRIDO] SDK REST exitoso - operación completada")
                        # También guardar en JSON como backup
                        self._guardar_cotizacion_offline(datos)
                        return resultado_sdk
                    else:
                        error_str = str(resultado_sdk.get('error', 'unknown'))
                        print(f"[HIBRIDO] SDK REST falló: {error_str}")
                        print(f"[HIBRIDO] SDK REST resultado completo: {json.dumps(resultado_sdk, default=str, indent=2)}")

                        # Fix #3: Si es colisión de número duplicado y quedan reintentos, regenerar y reintentar
                        es_colision = any(kw in error_str.lower() for kw in ['duplicate', 'unique', 'violation', 'already exists', '23505'])
                        if es_colision and intento < MAX_RETRIES - 1:
                            print(f"[GUARDAR] Colisión UNIQUE detectada en SDK REST, reintentando...")
                            continue

                        print("[HIBRIDO] Intentando fallback a PostgreSQL directo...")

                # 2. FALLBACK: PostgreSQL directo (solo si está disponible)
                if self.postgresql_disponible:
                    try:
                        print(f"[HIBRIDO] FALLBACK (intento {intento+1}/{MAX_RETRIES}): Intentando PostgreSQL directo...")
                        resultado_online = self._guardar_cotizacion_supabase(datos)

                        # También guardar en JSON como backup
                        self._guardar_cotizacion_offline(datos)

                        return resultado_online

                    except Exception as pg_error:
                        error_str = safe_str(pg_error)
                        print(f"[POSTGRES] Error guardando: {error_str}")

                        # Fix #3: Si es colisión y quedan reintentos, reintentar
                        es_colision = any(kw in error_str.lower() for kw in ['duplicate', 'unique', 'violation', 'already exists', '23505'])
                        if es_colision and intento < MAX_RETRIES - 1:
                            print(f"[GUARDAR] Colisión UNIQUE detectada en PG, reintentando...")
                            continue

                        print("[POSTGRES] Activando modo offline...")
                        self.modo_offline = True

                # 3. Guardar en JSON (modo offline o fallback)
                resultado_offline = self._guardar_cotizacion_offline(datos)
                if resultado_offline.get('success'):
                    return resultado_offline

                # Si el fallback offline también falló, reintentar si quedan intentos
                if intento < MAX_RETRIES - 1:
                    continue

                return resultado_offline

            # Si llegamos aquí, se agotaron los reintentos
            return {"success": False, "error": "No se pudo guardar la cotización después de múltiples intentos"}
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[GUARDAR] Error general: {error_msg}")
            return {"success": False, "error": error_msg}

    def _guardar_cotizacion_solo_insertar(self, datos: Dict) -> Dict:
        """Insert puro (sin update) para una nueva revisión.

        No regenera el folio ni cae al JSON offline sobre un folio existente:
        una colisión con el UNIQUE de `numero_cotizacion` se reporta como
        'duplicada' para que la ruta responda 409 y la revisión previa quede
        intacta.
        """
        numero_cotizacion = datos.get('numeroCotizacion')

        # 1. SDK REST (primario)
        if self.supabase_client:
            resultado_sdk = self._guardar_cotizacion_sdk(datos, solo_insertar=True)
            if resultado_sdk.get('success'):
                self._guardar_cotizacion_offline(datos)
                return resultado_sdk
            if resultado_sdk.get('tipo_error') == 'duplicada':
                return resultado_sdk

        # 2. PostgreSQL directo (fallback)
        if self.postgresql_disponible:
            try:
                resultado_pg = self._guardar_cotizacion_supabase(datos, solo_insertar=True)
            except Exception as pg_error:
                print(f"[GUARDAR] Error insert (PG): {safe_str(pg_error)}")
                resultado_pg = None
            if resultado_pg:
                if resultado_pg.get('success'):
                    self._guardar_cotizacion_offline(datos)
                    return resultado_pg
                if resultado_pg.get('tipo_error') == 'duplicada':
                    return resultado_pg

        # 3. Offline: insert solo si no existe (nunca overwrite).
        return self._guardar_cotizacion_offline_solo_insertar(datos)

    def _guardar_cotizacion_offline_solo_insertar(self, datos: Dict) -> Dict:
        """Inserta en el JSON local solo si el folio no existe (sin overwrite)."""
        try:
            data = self._cargar_datos_offline()
            cotizaciones = data.get("cotizaciones", [])
            numero_cotizacion = datos.get('numeroCotizacion')
            if any(cot.get('numeroCotizacion') == numero_cotizacion for cot in cotizaciones):
                return {
                    "success": False,
                    "tipo_error": "duplicada",
                    "error": "Ya existe una cotización con ese número",
                    "numero_cotizacion": numero_cotizacion,
                }
            if 'timestamp' not in datos:
                datos['timestamp'] = int(time.time() * 1000)
            if 'fechaCreacion' not in datos:
                datos['fechaCreacion'] = datetime.now().isoformat()
            cotizaciones.append(datos)
            data["cotizaciones"] = cotizaciones
            if self._guardar_datos_offline(data):
                return {
                    "success": True,
                    "numero_cotizacion": numero_cotizacion,
                    "modo": "offline",
                    "total_cotizaciones": len(cotizaciones),
                    "mensaje": "Guardado en JSON local",
                }
            return {"success": False, "error": "Error guardando archivo JSON"}
        except Exception as e:
            print(f"[OFFLINE] Error insert (solo_insertar): {safe_str(e)}")
            return {"success": False, "error": safe_str(e)}

    def contar_cotizaciones_company(self, company_id: str = None) -> int:
        """Cuenta las cotizaciones de una compañía (para límites de plan)."""
        if not company_id:
            return 0
        # 1. PostgreSQL directo (conteo exacto)
        try:
            if self.postgresql_disponible and self.pg_connection and not self.pg_connection.closed:
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT COUNT(*) FROM public.cotizaciones WHERE company_id = %s",
                    (company_id,)
                )
                count = cursor.fetchone()[0]
                cursor.close()
                return int(count)
        except Exception as e:
            print(f"[LIMITE] Error contando (PG): {safe_str(e)}")
        # 2. SDK REST (fallback)
        try:
            if self.supabase_client:
                resp = self.supabase_client.table('cotizaciones') \
                    .select('id').eq('company_id', company_id).execute()
                return len(resp.data or [])
        except Exception as e:
            print(f"[LIMITE] Error contando (SDK): {safe_str(e)}")
        return 0

    def _guardar_cotizacion_sdk(self, datos: Dict, solo_insertar: bool = False) -> Dict:
        """Guardar cotización usando Supabase SDK REST (fallback estable)"""
        try:
            print(f"[SDK_REST] INICIO - Guardando cotización via SDK REST")
            print(f"[SDK_REST] Cliente disponible: {'Sí' if self.supabase_client else 'No'}")
            
            if not self.supabase_client:
                raise Exception("SDK de Supabase no disponible")
            
            numero_cotizacion = datos.get('numeroCotizacion')
            datos_generales = dict(datos.get('datosGenerales', {}))
            items = datos.get('items', [])
            condiciones = datos.get('condiciones', {})
            revision = datos.get('datosGenerales', {}).get('revision', 1)
            try:
                revision = int(revision)
            except (ValueError, TypeError):
                revision = 1
            version = datos.get('version', '1.0.0')
            usuario = datos.get('usuario')
            observaciones = datos.get('observaciones')

            # condiciones se almacena dentro de datos_generales (no existe columna separada en la tabla)
            datos_generales['condiciones'] = condiciones if condiciones else {}

            print(f"[SDK_REST] Datos extraídos - Número: {numero_cotizacion}, Items: {len(items)}, Revisión: {revision}")
            print(f"[SDK_REST] Condiciones extraídas: {condiciones if condiciones else 'VACÍAS'}")

            # Timestamp y fecha
            timestamp = datos.get('timestamp', int(time.time() * 1000))
            fecha_creacion = datos.get('fechaCreacion')
            if isinstance(fecha_creacion, str):
                try:
                    datetime.fromisoformat(fecha_creacion.replace('Z', '+00:00'))
                except:
                    fecha_creacion = datetime.now().isoformat()
            else:
                fecha_creacion = datetime.now().isoformat()

            print(f"[SDK_REST] Fecha procesada: {fecha_creacion}")

            # Preservar texto introductorio IA (viene en el root del form o en datosGenerales)
            texto_intro = datos.get('textoIntroductorio') or datos_generales.get('textoIntroductorio', '')
            if texto_intro:
                datos_generales['textoIntroductorio'] = texto_intro

            # Preparar datos para SDK (condiciones ya incluida dentro de datos_generales)
            sdk_data = {
                'numero_cotizacion': numero_cotizacion,
                'datos_generales': datos_generales,
                'items': items,
                'revision': revision,
                'version': version,
                'fecha_creacion': fecha_creacion,
                'timestamp': timestamp,
                'usuario': usuario,
                'observaciones': observaciones,
                'company_id': datos.get('company_id')
            }
            
            print(f"[SDK_REST] Datos SDK preparados, verificando si cotización existe...")

            cotizacion_id = None
            if solo_insertar:
                # Insert puro: sin select→update. La carrera por el UNIQUE la
                # frena la BD; un duplicado se reporta como 'duplicada'.
                print(f"[SDK_REST] solo_insertar: INSERT puro (sin update)")
                try:
                    response = self.supabase_client.table('cotizaciones').insert(sdk_data).execute()
                    cotizacion_id = response.data[0]['id'] if response.data else None
                    print(f"[SDK_REST] INSERT exitoso - ID asignado: {cotizacion_id}")
                except Exception as insert_error:
                    err_str = safe_str(insert_error)
                    print(f"[SDK_REST] Error en INSERT: {err_str}")
                    if any(k in err_str.lower() for k in ['23505', 'duplicate', 'unique']):
                        return {
                            "success": False,
                            "tipo_error": "duplicada",
                            "error": "Ya existe una cotización con ese número",
                            "numero_cotizacion": numero_cotizacion,
                        }
                    raise Exception(f"Error insertando cotización: {err_str}")
            else:
                # Verificar si existe (para UPDATE vs INSERT)
                try:
                    existing = self.supabase_client.table('cotizaciones').select('id').eq('numero_cotizacion', numero_cotizacion).execute()
                    print(f"[SDK_REST] Verificación existencia: {'Encontrada' if existing.data else 'Nueva'}")
                except Exception as check_error:
                    print(f"[SDK_REST] Error verificando existencia: {safe_str(check_error)}")
                    raise Exception(f"Error verificando cotización existente: {safe_str(check_error)}")

                if existing.data:
                    # UPDATE existente: preservar company_id si no viene en los datos
                    if not sdk_data.get('company_id'):
                        sdk_data.pop('company_id', None)  # no sobreescribir con NULL
                    cotizacion_id = existing.data[0]['id']
                    print(f"[SDK_REST] Ejecutando UPDATE para ID {cotizacion_id}...")
                    try:
                        response = self.supabase_client.table('cotizaciones').update(sdk_data).eq('id', cotizacion_id).execute()
                        print(f"[SDK_REST] UPDATE exitoso - Cotización actualizada: {numero_cotizacion}")
                    except Exception as update_error:
                        print(f"[SDK_REST] Error en UPDATE: {safe_str(update_error)}")
                        raise Exception(f"Error actualizando cotización: {safe_str(update_error)}")
                else:
                    # INSERT nueva
                    print(f"[SDK_REST] Ejecutando INSERT nueva cotización...")
                    try:
                        response = self.supabase_client.table('cotizaciones').insert(sdk_data).execute()
                        cotizacion_id = response.data[0]['id'] if response.data else None
                        print(f"[SDK_REST] INSERT exitoso - ID asignado: {cotizacion_id}")
                    except Exception as insert_error:
                        print(f"[SDK_REST] Error en INSERT: {safe_str(insert_error)}")
                        print(f"[SDK_REST] Datos que causaron error: {json.dumps(sdk_data, default=str, indent=2)}")
                        raise Exception(f"Error insertando cotización: {safe_str(insert_error)}")
            
            # Verificar que el guardado fue exitoso
            print(f"[SDK_REST] Verificando guardado exitoso...")
            try:
                verify_response = self.supabase_client.table('cotizaciones').select('id').eq('numero_cotizacion', numero_cotizacion).execute()
                if verify_response.data:
                    print(f"[SDK_REST] VERIFICACIÓN OK - Cotización confirmada en Supabase")
                else:
                    print(f"[SDK_REST] VERIFICACIÓN FALLÓ - Cotización no encontrada después del guardado")
                    raise Exception("Cotización no encontrada después del guardado - operación falló")
            except Exception as verify_error:
                print(f"[SDK_REST] Error en verificación: {safe_str(verify_error)}")
                raise Exception(f"Error verificando guardado: {safe_str(verify_error)}")
            
            resultado = {
                "success": True,
                "id": cotizacion_id,
                "numero_cotizacion": numero_cotizacion,
                "modo": "sdk_rest",
                "mensaje": "Guardado via Supabase SDK REST"
            }
            
            print(f"[SDK_REST] ÉXITO - Operación completada: {numero_cotizacion}")
            return resultado
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SDK_REST] ERROR CRÍTICO guardando: {error_msg}")
            print(f"[SDK_REST] Tipo de error: {type(e).__name__}")
            # NO hacer raise aquí - permitir que el sistema use el siguiente fallback
            return {
                "success": False,
                "error": error_msg,
                "modo": "sdk_rest_failed",
                "numero_cotizacion": datos.get('numeroCotizacion', 'unknown')
            }

    def _guardar_cotizacion_supabase(self, datos: Dict, solo_insertar: bool = False) -> Dict:
        """Guardar cotización en Supabase PostgreSQL con reintentos automáticos"""
        
        # Extraer datos fuera del método de reintentos
        numero_cotizacion = datos.get('numeroCotizacion')
        datos_generales = datos.get('datosGenerales', {})
        items = datos.get('items', [])
        condiciones = datos.get('condiciones', {})
        revision = datos.get('datosGenerales', {}).get('revision', 1)
        try:
            revision = int(revision)
        except (ValueError, TypeError):
            revision = 1
        version = datos.get('version', '1.0.0')
        usuario = datos.get('usuario')
        observaciones = datos.get('observaciones')
        
        # Generar timestamp si no existe
        timestamp = datos.get('timestamp', int(time.time() * 1000))
        fecha_creacion = datos.get('fechaCreacion')
        
        # Convertir fecha_creacion si es string
        fecha_dt = datetime.now()
        if fecha_creacion:
            if isinstance(fecha_creacion, str):
                try:
                    fecha_dt = datetime.fromisoformat(fecha_creacion.replace('Z', '+00:00'))
                except:
                    fecha_dt = datetime.now()
        
        # NOTA: Condiciones se guardan dentro de datos_generales temporalmente
        datos_generales['condiciones'] = condiciones if condiciones else {}

        # Preservar texto introductorio IA (del root o de datosGenerales)
        texto_intro = datos.get('textoIntroductorio') or datos_generales.get('textoIntroductorio', '')
        if texto_intro:
            datos_generales['textoIntroductorio'] = texto_intro

        def _operacion_guardar():
            """Operación de guardado que será ejecutada con reintentos"""
            cursor = self.pg_connection.cursor()

            try:
                # Query de inserción/actualización. En solo_insertar se usa
                # ON CONFLICT DO NOTHING: si el folio ya existe no se inserta
                # ni se actualiza (la revisión previa queda intacta).
                if solo_insertar:
                    query = """
                        INSERT INTO cotizaciones (
                            numero_cotizacion, datos_generales, items, revision,
                            version, fecha_creacion, timestamp, usuario, observaciones, company_id
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        ) ON CONFLICT (numero_cotizacion) DO NOTHING
                        RETURNING id, numero_cotizacion;
                    """
                else:
                    query = """
                        INSERT INTO cotizaciones (
                            numero_cotizacion, datos_generales, items, revision,
                            version, fecha_creacion, timestamp, usuario, observaciones, company_id
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        ) ON CONFLICT (numero_cotizacion) DO UPDATE SET
                            datos_generales = EXCLUDED.datos_generales,
                            items = EXCLUDED.items,
                            revision = EXCLUDED.revision,
                            version = EXCLUDED.version,
                            usuario = EXCLUDED.usuario,
                            observaciones = EXCLUDED.observaciones,
                            company_id = COALESCE(EXCLUDED.company_id, cotizaciones.company_id),
                            updated_at = NOW()
                        RETURNING id, numero_cotizacion;
                    """

                cursor.execute(query, (
                    numero_cotizacion,
                    Json(datos_generales),
                    Json(items),
                    revision,
                    version,
                    fecha_dt,
                    timestamp,
                    usuario,
                    observaciones,
                    datos.get('company_id')
                ))

                resultado = cursor.fetchone()
                if resultado is None:
                    # solo_insertar + ON CONFLICT DO NOTHING: colisión, no se insertó.
                    self.pg_connection.rollback()
                    cursor.close()
                    return {
                        "success": False,
                        "tipo_error": "duplicada",
                        "error": "Ya existe una cotización con ese número",
                        "numero_cotizacion": numero_cotizacion,
                    }
                cotizacion_id = resultado['id']

                # Commit
                self.pg_connection.commit()
                cursor.close()

                print(f"[SUPABASE] Cotizacion guardada: ID={cotizacion_id}")

                return {
                    "success": True,
                    "id": cotizacion_id,
                    "numero_cotizacion": numero_cotizacion,
                    "modo": "online",
                    "mensaje": "Guardado en Supabase PostgreSQL con reintentos"
                }
                
            except Exception as e:
                # Rollback en caso de error
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor.close()
                raise e
        
        # Ejecutar con reintentos automáticos
        resultado = self._ejecutar_con_reintentos(
            _operacion_guardar,
            max_reintentos=3,
            descripcion=f"guardar cotización {numero_cotizacion}"
        )
        
        if resultado is None:
            # Los reintentos fallaron - el sistema ya está en modo offline
            raise Exception("Falló después de reintentos automáticos - modo offline activado")
        
        return resultado
    
    def _guardar_cotizacion_offline(self, datos: Dict) -> Dict:
        """Guardar cotización en JSON (modo offline)"""
        try:
            # Cargar datos existentes
            data = self._cargar_datos_offline()
            cotizaciones = data.get("cotizaciones", [])
            
            numero_cotizacion = datos.get('numeroCotizacion')
            
            # Buscar si ya existe (para actualizar)
            indice_existente = None
            for i, cot in enumerate(cotizaciones):
                if cot.get('numeroCotizacion') == numero_cotizacion:
                    indice_existente = i
                    break
            
            # Agregar timestamp si no existe
            if 'timestamp' not in datos:
                datos['timestamp'] = int(time.time() * 1000)
            
            if 'fechaCreacion' not in datos:
                datos['fechaCreacion'] = datetime.now().isoformat()
            
            # Actualizar o agregar
            if indice_existente is not None:
                cotizaciones[indice_existente] = datos
                print(f"[OFFLINE] Cotizacion actualizada: {numero_cotizacion}")
            else:
                cotizaciones.append(datos)
                print(f"[OFFLINE] Nueva cotizacion: {numero_cotizacion}")
            
            # Guardar archivo
            data["cotizaciones"] = cotizaciones
            if self._guardar_datos_offline(data):
                return {
                    "success": True,
                    "numero_cotizacion": numero_cotizacion,
                    "modo": "offline",
                    "total_cotizaciones": len(cotizaciones),
                    "mensaje": "Guardado en JSON local"
                }
            else:
                return {"success": False, "error": "Error guardando archivo JSON"}
                
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[OFFLINE] Error guardando: {error_msg}")
            return {"success": False, "error": error_msg}
    
    def buscar_cotizaciones(self, query: str, page: int = 1, per_page: int = 20,
                            company_id: str = None, incluir_imagen: bool = False) -> Dict:
        """
        Buscar cotizaciones con paginación y filtro por compañía.
        """
        try:
            # Normalizar paginación
            page = max(1, int(page or 1))
            per_page = max(1, int(per_page or 20))

            # SISTEMA HÍBRIDO TRIPLE LAYER:
            # 1. Intentar PostgreSQL directo (más rápido)
            if not self.modo_offline:
                try:
                    return self._buscar_cotizaciones_supabase(query, page, per_page, company_id, incluir_imagen=incluir_imagen)
                except Exception as pg_error:
                    print(f"[POSTGRES] Error en búsqueda: {safe_str(pg_error)}")
                    print("[POSTGRES] Intentando fallback a SDK REST...")

            # 2. Fallback a SDK REST (estable)
            if self.supabase_client:
                try:
                    return self._buscar_cotizaciones_sdk(query, page, per_page, company_id, incluir_imagen=incluir_imagen)
                except Exception as sdk_error:
                    print(f"[SDK_REST] Error en búsqueda: {safe_str(sdk_error)}")
                    print("[SDK_REST] Fallback a modo offline")

            # 3. Último recurso: JSON offline
            return self._buscar_cotizaciones_offline(query, page, per_page, company_id, incluir_imagen=incluir_imagen)

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[BUSCAR] Error general: {error_msg}")
            return {"error": error_msg}
    
    def _select_listado_sdk(self) -> str:
        """Select para listados sin dataUri usando aliases jsonb de PostgREST."""
        cols = "id,numero_cotizacion,items,revision,fecha_creacion,timestamp,usuario,observaciones,company_id"
        for k in _DG_KEYS_LISTADO:
            cols += f",dg_{k}:datos_generales->{k}"
        for sub in _IMG_REF_KEYS_LISTADO:
            if sub == "tamano_bytes":
                cols += f",dg_img_{sub}:datos_generales->imagenReferencia->{sub}"
            else:
                cols += f",dg_img_{sub}:datos_generales->imagenReferencia->>{sub}"
        return cols

    def _reconstruir_datos_generales_listado(self, row) -> Dict:
        """Reconstruye datos_generales desde columnas alias de PostgREST."""
        dg = {}
        for k in _DG_KEYS_LISTADO:
            v = row.get(f"dg_{k}")
            if v is not None:
                dg[k] = v
        img = {}
        for sub in _IMG_REF_KEYS_LISTADO:
            v = row.get(f"dg_img_{sub}")
            if v is not None:
                img[sub] = v
        if img:
            dg["imagenReferencia"] = img
        return dg

    def _buscar_cotizaciones_sdk(self, query: str, page: int, per_page: int,
                                   company_id: str = None, incluir_imagen: bool = False) -> Dict:
        """Buscar cotizaciones usando Supabase SDK REST"""
        try:
            if not self.supabase_client:
                raise Exception("SDK de Supabase no disponible")

            # Construir query base
            if incluir_imagen:
                base_query = self.supabase_client.table('cotizaciones').select('*')
            else:
                base_query = self.supabase_client.table('cotizaciones').select(self._select_listado_sdk())

            # Filtrar por compañía (siempre que se provea)
            if company_id:
                base_query = base_query.eq('company_id', company_id)

            # Aplicar filtros si hay query
            if query and query.strip():
                or_filter = f'numero_cotizacion.ilike.%{query}%,datos_generales->>cliente.ilike.%{query}%,datos_generales->>vendedor.ilike.%{query}%,datos_generales->>proyecto.ilike.%{query}%'
                filtered_query = base_query.or_(or_filter)
            else:
                filtered_query = base_query
            
            # Aplicar ordenamiento y paginación
            start = (page - 1) * per_page
            end = start + per_page - 1
            
            ordered_query = filtered_query.order('fecha_creacion', desc=True).range(start, end)
            
            # Ejecutar query
            response = ordered_query.execute()
            resultados_raw = response.data
            
            # Obtener total count (requiere query separada)
            count_base = self.supabase_client.table('cotizaciones').select('id', count='exact', head=True)
            if company_id:
                count_base = count_base.eq('company_id', company_id)
            if query and query.strip():
                count_query = count_base.or_(or_filter)
            else:
                count_query = count_base
            
            count_response = count_query.execute()
            total = int(count_response.count or 0)
            
            # Convertir a formato compatible con PostgreSQL response
            cotizaciones = []
            for row in resultados_raw:
                if incluir_imagen:
                    datos_generales = row.get('datos_generales', {})
                else:
                    datos_generales = self._reconstruir_datos_generales_listado(row)
                cotizacion = {
                    "_id": str(row['id']),
                    "numeroCotizacion": row['numero_cotizacion'],
                    "datosGenerales": datos_generales,
                    "items": row['items'],
                    "revision": row['revision'],
                    "fechaCreacion": row['fecha_creacion'],
                    "timestamp": row['timestamp'],
                    "usuario": row['usuario'],
                    "observaciones": row['observaciones'],
                    "company_id": row.get('company_id')
                }
                cotizaciones.append(cotizacion)
            
            total_pages = (total + per_page - 1) // per_page
            
            print(f"[SDK_REST] Encontradas {len(cotizaciones)} de {total} cotizaciones")
            
            return {
                "resultados": cotizaciones,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": total_pages,
                "modo": "sdk_rest"
            }
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SDK_REST] Error en búsqueda: {error_msg}")
            raise e

    def _buscar_cotizaciones_supabase(self, query: str, page: int, per_page: int,
                                        company_id: str = None, incluir_imagen: bool = False) -> Dict:
        """Buscar cotizaciones en Supabase PostgreSQL con filtro de compañía."""
        try:
            cursor = self.pg_connection.cursor()

            # Filtro base de compañía (siempre que se provea)
            company_filter = ""
            company_params = ()
            if company_id:
                company_filter = " AND company_id = %s"
                company_params = (company_id,)

            # Expresión para datos_generales (sin dataUri si no se incluye imagen)
            dg_expr = "datos_generales" if incluir_imagen else _DG_SIN_DATAURI_SQL

            # Construir query de búsqueda
            if not query:
                count_query = f"SELECT COUNT(*) as total FROM cotizaciones WHERE 1=1{company_filter};"
                search_query = f"""
                    SELECT id, numero_cotizacion, {dg_expr} AS datos_generales, items,
                           revision, fecha_creacion, timestamp, usuario, observaciones,
                           company_id
                    FROM cotizaciones WHERE 1=1{company_filter}
                    ORDER BY fecha_creacion DESC
                    LIMIT %s OFFSET %s;
                """
                count_params = company_params
                search_params = company_params + (per_page, (page - 1) * per_page)
            else:
                search_conditions = f"""
                    (numero_cotizacion ILIKE %s OR
                    datos_generales->>'cliente' ILIKE %s OR
                    datos_generales->>'vendedor' ILIKE %s OR
                    datos_generales->>'proyecto' ILIKE %s OR
                    datos_generales->>'atencionA' ILIKE %s OR
                    datos_generales->>'contacto' ILIKE %s)
                """

                query_pattern = f"%{query}%"
                count_query = f"""
                    SELECT COUNT(*) as total FROM cotizaciones
                    WHERE {search_conditions}{company_filter};
                """
                search_query = f"""
                    SELECT id, numero_cotizacion, {dg_expr} AS datos_generales, items,
                           revision, fecha_creacion, timestamp, usuario, observaciones,
                           company_id
                    FROM cotizaciones
                    WHERE {search_conditions}{company_filter}
                    ORDER BY fecha_creacion DESC
                    LIMIT %s OFFSET %s;
                """
                count_params = tuple([query_pattern] * 6) + company_params
                search_params = tuple([query_pattern] * 6) + company_params + (per_page, (page - 1) * per_page)
            
            # Ejecutar conteo
            cursor.execute(count_query, count_params)
            total = cursor.fetchone()['total']
            
            # Ejecutar búsqueda
            cursor.execute(search_query, search_params)
            resultados = cursor.fetchall()
            
            # Convertir a formato compatible
            cotizaciones = []
            for row in resultados:
                cotizacion = {
                    "_id": str(row['id']),
                    "numeroCotizacion": row['numero_cotizacion'],
                    "datosGenerales": row['datos_generales'],
                    "items": row['items'],
                    "revision": row['revision'],
                    "fechaCreacion": row['fecha_creacion'].isoformat() if row['fecha_creacion'] else None,
                    "timestamp": row['timestamp'],
                    "usuario": row['usuario'],
                    "observaciones": row['observaciones'],
                    "company_id": row['company_id']
                }
                cotizaciones.append(cotizacion)
            
            cursor.close()
            
            total_pages = (total + per_page - 1) // per_page
            
            print(f"[SUPABASE] Encontradas {len(cotizaciones)} de {total} cotizaciones")
            
            return {
                "resultados": cotizaciones,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": total_pages,
                "modo": "online"
            }
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SUPABASE] Error en búsqueda: {error_msg}")
            raise e

    def _buscar_cotizaciones_offline(self, query: str, page: int, per_page: int,
                                      company_id: str = None, incluir_imagen: bool = False) -> Dict:
        """Buscar cotizaciones en JSON offline"""
        try:
            print(f"[OFFLINE] Iniciando busqueda offline con query: '{query}'")
            data = self._cargar_datos_offline()
            cotizaciones = data.get("cotizaciones", [])
            print(f"[OFFLINE] Cargadas {len(cotizaciones)} cotizaciones del JSON")
            
            if len(cotizaciones) > 0:
                print(f"[OFFLINE] Primera cotizacion: {list(cotizaciones[0].keys())}")
                if 'datosGenerales' in cotizaciones[0]:
                    dg = cotizaciones[0]['datosGenerales']
                    print(f"[OFFLINE] datosGenerales: {list(dg.keys())}")
                    print(f"[OFFLINE] Cliente: '{dg.get('cliente', 'N/A')}'")
                    print(f"[OFFLINE] numeroCotizacion (root): '{cotizaciones[0].get('numeroCotizacion', 'N/A')}'")
                else:
                    print(f"[OFFLINE] No hay datosGenerales en primera cotizacion")
            
            # Filtrar por company_id primero
            if company_id:
                antes = len(cotizaciones)
                cotizaciones = [
                    c for c in cotizaciones
                    if c.get("company_id") == company_id
                ]
                print(f"[OFFLINE] Filtro company_id: {antes} → {len(cotizaciones)}")

            if not query:
                resultados = cotizaciones
            else:
                # Filtrar por query
                resultados = []
                query_lower = query.lower()

                for cot in cotizaciones:
                    datos_generales = cot.get("datosGenerales", {})

                    # Buscar en múltiples campos
                    if (query_lower in safe_str(cot.get("numeroCotizacion", "")).lower() or
                        query_lower in safe_str(datos_generales.get("cliente", "")).lower() or
                        query_lower in safe_str(datos_generales.get("vendedor", "")).lower() or
                        query_lower in safe_str(datos_generales.get("atencionA", "")).lower() or
                        query_lower in safe_str(datos_generales.get("proyecto", "")).lower() or
                        query_lower in safe_str(datos_generales.get("contacto", "")).lower()):
                        resultados.append(cot)
            
            # Ordenar por timestamp (más recientes primero)
            resultados.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
            
            # Paginación
            total = len(resultados)
            start = (page - 1) * per_page
            end = start + per_page
            resultados_pagina = resultados[start:end]

            # Sin imagen completa: quitar dataUri (copias, no muta el JSON cargado)
            if not incluir_imagen:
                resultados_pagina = [
                    {**cot, "datosGenerales": _sin_datauri(cot.get("datosGenerales", {}))}
                    for cot in resultados_pagina
                ]
            
            total_pages = (total + per_page - 1) // per_page
            
            print(f"[OFFLINE] Encontradas {len(resultados_pagina)} de {total} cotizaciones")
            
            return {
                "resultados": resultados_pagina,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": total_pages,
                "modo": "offline"
            }
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[OFFLINE] Error en búsqueda: {error_msg}")
            return {"error": error_msg}
    
    def obtener_cotizacion(self, numero_cotizacion: str) -> Dict:
        """
        Obtener cotización específica por número.
        Busca primero por numero_cotizacion; si no encuentra y el valor
        es numérico, intenta también por id (clave primaria).
        API compatible con DatabaseManager
        """
        # === Búsqueda primaria: por numero_cotizacion ===
        resultado = self._buscar_cotizacion_en_capas(numero_cotizacion, columna='numero_cotizacion')
        if resultado.get('encontrado'):
            return resultado

        # === Fallback: si el ID es numérico, buscar por clave primaria ===
        if numero_cotizacion.isdigit():
            print(f"[HIBRIDO_GET] Búsqueda por numero_cotizacion='{numero_cotizacion}' falló — intentando por id...")
            resultado_por_id = self._buscar_cotizacion_en_capas(numero_cotizacion, columna='id')
            if resultado_por_id.get('encontrado'):
                return resultado_por_id

        return resultado  # {"encontrado": False, ...}

    def _buscar_cotizacion_en_capas(self, valor: str, columna: str = 'numero_cotizacion') -> Dict:
        """Busca una cotización recorriendo las 3 capas (SDK → PostgreSQL → offline)."""
        try:
            # 1. PRIORIDAD: SDK REST de Supabase
            if self.supabase_client:
                try:
                    print(f"[HIBRIDO_GET] PRIORIDAD 1: SDK REST buscando por {columna}='{valor}'...")
                    resultado = self._obtener_cotizacion_sdk(valor, columna=columna)
                    if resultado.get('encontrado'):
                        return resultado
                    print(f"[HIBRIDO_GET] SDK REST no encontró (columna={columna}), intentando PostgreSQL...")
                except Exception as sdk_error:
                    print(f"[SDK_REST] Error: {safe_str(sdk_error)} — intentando PostgreSQL...")

            # 2. FALLBACK: PostgreSQL directo
            if self.postgresql_disponible:
                try:
                    print(f"[HIBRIDO_GET] FALLBACK: PostgreSQL buscando por {columna}='{valor}'...")
                    resultado = self._obtener_cotizacion_supabase(valor, columna=columna)
                    if resultado.get('encontrado'):
                        return resultado
                    print(f"[HIBRIDO_GET] PostgreSQL no encontró (columna={columna}), intentando offline...")
                except Exception as pg_error:
                    print(f"[POSTGRES] Error: {safe_str(pg_error)} — intentando offline...")

            # 3. ÚLTIMO RECURSO: JSON offline
            print(f"[HIBRIDO_GET] ÚLTIMO RECURSO: Offline buscando por {columna}='{valor}'...")
            return self._obtener_cotizacion_offline(valor, columna=columna)

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[OBTENER] Error general: {error_msg}")
            return {"error": error_msg, "encontrado": False}
    
    def _obtener_cotizacion_sdk(self, numero_cotizacion: str, columna: str = 'numero_cotizacion') -> Dict:
        """Obtener cotización específica usando Supabase SDK REST"""
        try:
            if not self.supabase_client:
                raise Exception("SDK de Supabase no disponible")

            valor_busqueda = int(numero_cotizacion) if columna == 'id' else numero_cotizacion
            response = self.supabase_client.table('cotizaciones').select('*').eq(columna, valor_busqueda).execute()
            
            if not response.data:
                return {"encontrado": False, "error": "Cotización no encontrada"}
            
            row = response.data[0]
            
            # Extraer condiciones de datos_generales si existen (compatibilidad)
            datos_generales = row['datos_generales'] or {}
            condiciones = datos_generales.pop('condiciones', {}) if isinstance(datos_generales, dict) else {}

            # Normalizar aliases históricos para que el frontend siempre encuentre los campos
            if isinstance(condiciones, dict):
                if condiciones.get('condicionesPago') and not condiciones.get('terminos'):
                    condiciones['terminos'] = condiciones['condicionesPago']
                if condiciones.get('comentariosAdicionales') and not condiciones.get('comentarios'):
                    condiciones['comentarios'] = condiciones['comentariosAdicionales']

            # Corregir revision desde numero de cotizacion (fix para datos legacy)
            revision = row['revision']
            if revision == 1:
                import re
                match = re.search(r'-R(\d+)-', str(row['numero_cotizacion']))
                if match:
                    revision_parseada = int(match.group(1))
                    if revision_parseada > 1:
                        revision = revision_parseada

            cotizacion = {
                "_id": str(row['id']),
                "numeroCotizacion": row['numero_cotizacion'],
                "datosGenerales": datos_generales,
                "items": row['items'] or [],
                "condiciones": condiciones,
                "revision": revision,
                "fechaCreacion": str(row['fecha_creacion']) if row['fecha_creacion'] else None,
                "timestamp": row['timestamp'],
                "usuario": row['usuario'],
                "observaciones": row['observaciones'],
                "company_id": row.get('company_id')
            }

            print(f"[SDK_REST] Cotización obtenida: {numero_cotizacion}")
            return {"encontrado": True, "item": cotizacion}
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SDK_REST] Error obteniendo cotización: {error_msg}")
            raise e

    def _obtener_cotizacion_supabase(self, numero_cotizacion: str, columna: str = 'numero_cotizacion') -> Dict:
        """Obtener cotización desde Supabase"""
        try:
            # Whitelist de columnas permitidas (evita SQL injection)
            columnas_permitidas = {'numero_cotizacion', 'id'}
            if columna not in columnas_permitidas:
                raise ValueError(f"Columna no permitida: {columna}")

            cursor = self.pg_connection.cursor()

            valor_busqueda = int(numero_cotizacion) if columna == 'id' else numero_cotizacion
            query = f"""
                SELECT id, numero_cotizacion, datos_generales, items,
                       revision, fecha_creacion, timestamp, usuario, observaciones,
                       company_id
                FROM cotizaciones
                WHERE {columna} = %s;
            """

            cursor.execute(query, (valor_busqueda,))
            row = cursor.fetchone()
            cursor.close()
            
            if not row:
                return {"encontrado": False, "error": "Cotización no encontrada"}
            
            # Extraer condiciones de datos_generales si existen
            datos_generales = row['datos_generales'] or {}
            condiciones = datos_generales.pop('condiciones', {}) if isinstance(datos_generales, dict) else {}

            # Normalizar aliases históricos para que el frontend siempre encuentre los campos
            if isinstance(condiciones, dict):
                if condiciones.get('condicionesPago') and not condiciones.get('terminos'):
                    condiciones['terminos'] = condiciones['condicionesPago']
                if condiciones.get('comentariosAdicionales') and not condiciones.get('comentarios'):
                    condiciones['comentarios'] = condiciones['comentariosAdicionales']

            # Corregir revision desde numero de cotizacion (fix para datos legacy)
            revision = row['revision']
            if revision == 1:
                import re
                match = re.search(r'-R(\d+)-', str(row['numero_cotizacion']))
                if match:
                    revision_parseada = int(match.group(1))
                    if revision_parseada > 1:
                        revision = revision_parseada

            cotizacion = {
                "_id": str(row['id']),
                "numeroCotizacion": row['numero_cotizacion'],
                "datosGenerales": datos_generales,
                "items": row['items'] or [],
                "condiciones": condiciones,
                "revision": revision,
                "fechaCreacion": row['fecha_creacion'].isoformat() if row['fecha_creacion'] else None,
                "timestamp": row['timestamp'],
                "usuario": row['usuario'],
                "observaciones": row['observaciones'],
                "company_id": row['company_id']
            }

            return {"encontrado": True, "item": cotizacion}
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[SUPABASE] Error obteniendo cotización: {error_msg}")
            raise e
    
    def _obtener_cotizacion_offline(self, numero_cotizacion: str, columna: str = 'numero_cotizacion') -> Dict:
        """Obtener cotización desde JSON offline"""
        try:
            data = self._cargar_datos_offline()
            cotizaciones = data.get("cotizaciones", [])

            for cot in cotizaciones:
                # Si buscamos por id, comparar con _id (string) o id (int)
                if columna == 'id':
                    match = (str(cot.get('_id')) == numero_cotizacion or
                             str(cot.get('id')) == numero_cotizacion)
                else:
                    match = (cot.get('numeroCotizacion') == numero_cotizacion)

                if match:
                    # Normalizar aliases historicos en condiciones
                    condiciones = cot.get('condiciones')
                    # Si no hay condiciones en nivel raiz, buscar dentro de datosGenerales
                    if not condiciones:
                        dg = cot.get('datosGenerales', {})
                        if isinstance(dg, dict):
                            condiciones = dg.get('condiciones', {})
                    if isinstance(condiciones, dict):
                        if 'condicionesPago' in condiciones and 'terminos' not in condiciones:
                            condiciones['terminos'] = condiciones['condicionesPago']
                        if 'comentariosAdicionales' in condiciones and 'comentarios' not in condiciones:
                            condiciones['comentarios'] = condiciones['comentariosAdicionales']
                    # Asegurar que items es siempre lista
                    if cot.get('items') is None:
                        cot['items'] = []
                    return {"encontrado": True, "item": cot}

            return {"encontrado": False, "error": "Cotización no encontrada"}

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[OFFLINE] Error obteniendo cotización: {error_msg}")
            return {"error": error_msg, "encontrado": False}
    
    def obtener_todas_cotizaciones(self, page: int = 1, per_page: int = 20) -> Dict:
        """
        Obtener todas las cotizaciones con paginación
        API compatible con DatabaseManager
        """
        return self.buscar_cotizaciones("", page, per_page)
    
    def generar_numero_automatico(self, datos_generales: Dict) -> str:
        """
        Generar número automático de cotización
        Formato: CLIENTE-<CODIGO>-VENDEDOR-###-R#-PROYECTO

        Fix #5: Redirigido a generar_numero_cotizacion() que usa el contador
        atómico de PostgreSQL. La implementación anterior usaba COUNT(*) por
        vendedor (no atómico, ignoraba el cliente, y producía números incorrectos).
        """
        try:
            print(f"[NUMERO] Datos generales recibidos (redirigiendo a contador atómico): {datos_generales}")

            cliente = safe_str(datos_generales.get('cliente', 'CLIENTE'))
            vendedor = safe_str(datos_generales.get('vendedor', 'VEND'))
            proyecto = safe_str(datos_generales.get('proyecto', 'PROYECTO'))

            if not cliente or cliente.strip() == '':
                cliente = 'CLIENTE'
            if not vendedor or vendedor.strip() == '':
                vendedor = 'VEND'
            if not proyecto or proyecto.strip() == '':
                proyecto = 'PROYECTO'

            # Delegar al método con contador atómico (Fix #5)
            return self.generar_numero_cotizacion(cliente, vendedor, proyecto, revision=1)

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[NUMERO] Error generando: {error_msg}")
            timestamp = int(time.time())
            return f"GEN-AUTO-{timestamp}-R1"
    
    def _resolve_company_code(self, company_id=None) -> str:
        """Devuelve el código corto de compañía para el folio (multi-tenant)."""
        codigo = None
        if company_id:
            company = self.get_company_by_id(company_id)
            if company:
                codigo = company.get('codigo')
                if not codigo and company.get('slug'):
                    codigo = re.sub(r'[^A-Za-z0-9]', '', str(company['slug'])).upper()
        return codigo or 'GEN'

    def generar_numero_cotizacion(self, cliente, vendedor, proyecto, revision=1, company_code=None):
        """
        Genera un número de cotización automáticamente con el formato:
        CLIENTE-<CODIGO>-INICIALES_VENDEDOR-###-R#-PROYECTO
        
        Con numeración consecutiva irrepetible usando PostgreSQL atomic operations
        """
        try:
            if not company_code:
                company_code = 'GEN'
            company_code = re.sub(r'[^A-Z0-9]', '', str(company_code)).upper() or 'GEN'
            print(f"[NUMERO_COTIZACION] Generando para: Cliente='{cliente}', Vendedor='{vendedor}', Proyecto='{proyecto}', Revision={revision}, Codigo='{company_code}'")

            # Normalizar datos de entrada con acentos y espacios
            if cliente:
                cliente = unicodedata.normalize('NFKD', cliente).encode('ASCII', 'ignore').decode('ASCII').upper()
                cliente = re.sub(r'[^A-Z0-9]', '-', cliente)[:10]
            else:
                cliente = "CLIENTE"

            if proyecto:
                proyecto = unicodedata.normalize('NFKD', proyecto).encode('ASCII', 'ignore').decode('ASCII').upper()
                # Permitir espacios en el nombre del proyecto, eliminar otros caracteres especiales
                proyecto = re.sub(r'[^A-Z0-9 ]', '', proyecto)
                # Limpiar espacios múltiples y recortar
                proyecto = ' '.join(proyecto.split())[:50]
            else:
                proyecto = "PROYECTO"

            # Obtener las iniciales del vendedor (máximo 2 letras)
            iniciales_vendedor = ""
            if vendedor:
                vendedor_normalizado = unicodedata.normalize('NFKD', vendedor).encode('ASCII', 'ignore').decode('ASCII').upper()
                palabras = vendedor_normalizado.strip().split()
                for palabra in palabras[:2]:  # Máximo 2 palabras
                    if palabra and palabra[0].isalpha():
                        iniciales_vendedor += palabra[0].upper()
                if len(iniciales_vendedor) < 2 and len(palabras) > 0:
                    # Si solo hay una palabra, tomar las primeras 2 letras
                    primera_palabra = palabras[0]
                    iniciales_vendedor = primera_palabra[:2].upper()

            if not iniciales_vendedor:
                iniciales_vendedor = "XX"

            print(f"[NUMERO_COTIZACION] Normalizados - Cliente: '{cliente}', Iniciales: '{iniciales_vendedor}', Proyecto: '{proyecto}'")
            
            # Generar patrón base para buscar números consecutivos
            patron_base = f"{cliente}-{company_code}-{iniciales_vendedor}"
            numero_consecutivo = self._obtener_siguiente_consecutivo(patron_base)
            
            # Formatear número completo
            numero_cotizacion = f"{cliente}-{company_code}-{iniciales_vendedor}-{numero_consecutivo:03d}-R{revision}-{proyecto}"
            
            print(f"[NUMERO_COTIZACION] Generado: {numero_cotizacion}")
            return numero_cotizacion
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[NUMERO_COTIZACION] Error generando: {error_msg}")
            # Fallback a número único basado en timestamp
            timestamp = int(time.time())
            return f"{company_code}-{timestamp}-R{revision}"
    
    def generar_numero_revision(self, numero_cotizacion_original, nueva_revision):
        """
        Genera un número de cotización para una nueva revisión manteniendo 
        el mismo número base pero actualizando la revisión
        Formato: CLIENTE-<CODIGO>-INICIALES-###-R#-PROYECTO
        """
        try:
            print(f"[NUMERO_REVISION] Original: '{numero_cotizacion_original}', Nueva revisión: {nueva_revision}")

            # Caso 1: Formato normal con proyecto al final: CLIENTE-<CODIGO>-VE-001-R1-PROYECTO
            patron_con_proyecto = r'-R\d+-'
            match = re.search(patron_con_proyecto, numero_cotizacion_original)

            if match:
                # Extraer la parte antes de -R y el proyecto después de -R#-
                inicio_revision = match.start()
                final_revision = match.end()

                base = numero_cotizacion_original[:inicio_revision]
                proyecto_parte = numero_cotizacion_original[final_revision:]

                # Generar nuevo número con la nueva revisión
                nuevo_numero = f"{base}-R{nueva_revision}-{proyecto_parte}"
                print(f"[NUMERO_REVISION] Generado: {nuevo_numero}")
                return nuevo_numero

            # Caso 2: Formato sin proyecto al final: <CODIGO>-1234567-R1
            patron_sin_proyecto = r'-R\d+$'
            match_final = re.search(patron_sin_proyecto, numero_cotizacion_original)

            if match_final:
                base = numero_cotizacion_original[:match_final.start()]
                nuevo_numero = f"{base}-R{nueva_revision}"
                print(f"[NUMERO_REVISION] Generado (sin proyecto): {nuevo_numero}")
                return nuevo_numero

            # Fallback: el número no tiene ningún patrón de revisión reconocido
            print(f"[NUMERO_REVISION] Formato no reconocido, agregando revisión al final")
            nuevo_numero = f"{numero_cotizacion_original}-R{nueva_revision}"
            print(f"[NUMERO_REVISION] Generado (fallback): {nuevo_numero}")
            return nuevo_numero
                
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[NUMERO_REVISION] Error generando: {error_msg}")
            return f"{numero_cotizacion_original}-R{nueva_revision}"

    def generar_numero_simple(self, company_id: str = None) -> str:
        """
        Genera un número para una cotización simple (plan 'pdf').

        Formato: PDF-{8 chars de company_id}-###  (ej. PDF-3F2A9B7C-001).
        Incluye el prefijo de compañía para evitar colisiones entre tenants.
        Reutiliza la numeración atómica de _obtener_siguiente_consecutivo.
        """
        try:
            if company_id:
                sufijo = re.sub(r'[^A-Za-z0-9]', '', str(company_id))[:8].upper()
            else:
                sufijo = "GENERAL"
            patron_base = f"PDF-{sufijo}"
            consecutivo = self._obtener_siguiente_consecutivo(patron_base)
            numero = f"{patron_base}-{consecutivo:03d}"
            print(f"[NUMERO_SIMPLE] Generado: {numero}")
            return numero
        except Exception as e:
            print(f"[NUMERO_SIMPLE] Error generando: {safe_str(e)}")
            return f"PDF-{int(time.time())}"

    def _ensure_counter_table(self):
        """
        Asegura que la tabla cotizacion_counters existe en la base de datos.
        Fix #1 - Race Condition: Esta tabla es esencial para la numeración atómica.
        """
        try:
            cursor = self.pg_connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cotizacion_counters (
                    patron VARCHAR(100) PRIMARY KEY,
                    ultimo_numero INTEGER DEFAULT 0,
                    descripcion TEXT,
                    created_at TIMESTAMP DEFAULT NOW(),
                    updated_at TIMESTAMP DEFAULT NOW()
                );
            """)
            self.pg_connection.commit()
            cursor.close()
            print("[SUPABASE] Tabla cotizacion_counters verificada/creada exitosamente")
        except Exception as e:
            print(f"[SUPABASE] Error creando cotizacion_counters: {safe_str(e)}")
            raise

    def _sincronizar_contadores(self):
        """
        Sincroniza la tabla cotizacion_counters con las cotizaciones existentes.
        Fix #4 - Counter Drift: Asegura que los contadores atómicos partan del
        máximo real de cada patrón, evitando colisiones con números ya usados.
        """
        try:
            cursor = self.pg_connection.cursor()

            # Insertar/actualizar contadores basados en cotizaciones existentes
            # Usa regex PostgreSQL para extraer patrón base y número consecutivo
            cursor.execute("""
                INSERT INTO cotizacion_counters (patron, ultimo_numero, descripcion)
                SELECT
                    SUBSTRING(numero_cotizacion FROM '^(.*)-\\d{3}-R\\d+-.*$') as patron,
                    MAX(CAST(SUBSTRING(numero_cotizacion FROM '-(\\d{3})-R\\d+-') AS INTEGER)) as max_num,
                    'Sincronizado desde cotizaciones existentes'
                FROM cotizaciones
                WHERE numero_cotizacion ~ '-\\d{3}-R\\d+-'
                GROUP BY patron
                ON CONFLICT (patron)
                DO UPDATE SET
                    ultimo_numero = GREATEST(cotizacion_counters.ultimo_numero, EXCLUDED.ultimo_numero),
                    updated_at = NOW()
            """)
            rows_affected = cursor.rowcount
            self.pg_connection.commit()
            cursor.close()

            if rows_affected > 0:
                print(f"[SUPABASE] Contadores sincronizados: {rows_affected} patrones actualizados")
            else:
                print("[SUPABASE] Contadores ya estaban sincronizados")

        except Exception as e:
            print(f"[SUPABASE] Error sincronizando contadores: {safe_str(e)}")
            try:
                self.pg_connection.rollback()
            except:
                pass
            # No relanzar — el sistema puede funcionar sin sincronización

    def _obtener_siguiente_consecutivo(self, patron_base):
        """
        Obtiene el siguiente número consecutivo para un patrón base dado
        Implementa lógica atómica para evitar números duplicados

        PRIORIDAD CORREGIDA (Fix #1 - Race Condition):
        - Priority 1: Contador atómico PostgreSQL (cotizacion_counters) — 100% irrepetible
        - Priority 2: SDK REST (fallback si PG no está disponible)
        - Priority 3: JSON local (modo offline)

        La prioridad anterior (SDK primero) causaba race conditions porque
        el SELECT max()+1 del SDK NO es atómico y permitía duplicados
        bajo carga concurrente para el mismo patrón base.
        """
        try:
            print(f"[CONSECUTIVO] Buscando siguiente para patrón: '{patron_base}'")

            # Prioridad 1: PostgreSQL directo (contador atómico - 100% irrepetible)
            if self.postgresql_disponible:
                try:
                    return self._obtener_consecutivo_supabase(patron_base)
                except Exception as pg_error:
                    print(f"[CONSECUTIVO] Contador atómico PG falló: {safe_str(pg_error)}, degradando a SDK REST...")
                    # Caer gracefulmente a Priority 2

            # Prioridad 2: SDK REST de Supabase (fallback si PG no disponible)
            if self.supabase_client:
                return self._obtener_consecutivo_sdk(patron_base)

            # Prioridad 3: JSON local (modo offline)
            return self._obtener_consecutivo_offline(patron_base)

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[CONSECUTIVO] Error obteniendo: {error_msg}")
            return 1

    def _extraer_consecutivo(self, numero_cotizacion):
        """
        Extrae el número consecutivo de un número de cotización usando regex.
        Fix #2: Reemplaza el parsing frágil por índice de segmento (que fallaba
        con nombres de cliente que contienen guiones).

        Formato esperado: CLIENTE-<CODIGO>-INICIALES-###-R#-PROYECTO
        Busca 3 dígitos justo antes de -R<digitos>-
        """
        match = re.search(r'-(\d{3})-R\d+-', numero_cotizacion)
        if match:
            return int(match.group(1))
        return None

    def _obtener_consecutivo_sdk(self, patron_base):
        """
        Obtener consecutivo consultando Supabase via SDK REST.
        Más confiable que PostgreSQL directo porque no depende de SSL/conexión directa.
        Consulta las cotizaciones existentes para encontrar el máximo número y retorna max+1.
        """
        try:
            print(f"[CONTADOR_SDK] Obteniendo siguiente para patrón: '{patron_base}'")

            # Buscar todas las cotizaciones que coincidan con el patrón
            patron_sql = f"{patron_base}-%"
            result = self.supabase_client.table('cotizaciones').select('numero_cotizacion').like('numero_cotizacion', patron_sql).execute()

            # Fix #2: Usar regex para extraer el consecutivo en vez de índice por segmento
            numeros_existentes = []

            for row in result.data or []:
                numero_cot = row.get('numero_cotizacion', '')
                if numero_cot.startswith(patron_base):
                    consecutivo = self._extraer_consecutivo(numero_cot)
                    if consecutivo is not None:
                        numeros_existentes.append(consecutivo)

            siguiente = max(numeros_existentes) + 1 if numeros_existentes else 1
            print(f"[CONTADOR_SDK] Siguiente={siguiente} para patrón '{patron_base}', existentes: {sorted(numeros_existentes)}")
            return siguiente

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[CONTADOR_SDK] Error: {error_msg}, usando fallback offline")
            return self._obtener_consecutivo_offline(patron_base)
    
    def _obtener_consecutivo_supabase(self, patron_base):
        """Obtener consecutivo usando tabla de contadores atómica - 100% irrepetible"""
        try:
            cursor = self.pg_connection.cursor()
            
            print(f"[CONTADOR_ATOMICO] Obteniendo siguiente para patrón: '{patron_base}'")
            
            # Operación atómica usando ON CONFLICT para increment
            query = """
                INSERT INTO cotizacion_counters (patron, ultimo_numero, descripcion) 
                VALUES (%s, 1, %s)
                ON CONFLICT (patron) 
                DO UPDATE SET 
                    ultimo_numero = cotizacion_counters.ultimo_numero + 1,
                    updated_at = NOW()
                RETURNING ultimo_numero;
            """
            
            descripcion = f"Contador automático para {patron_base}"
            cursor.execute(query, (patron_base, descripcion))
            
            # Obtener el número asignado
            resultado = cursor.fetchone()
            siguiente = resultado['ultimo_numero']
            
            # Commit inmediato para liberar el lock
            self.pg_connection.commit()
            cursor.close()
            
            print(f"[CONTADOR_ATOMICO] Número asignado: {siguiente} para patrón '{patron_base}'")
            
            return siguiente
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[CONTADOR_ATOMICO] Error: {error_msg}")
            
            # Rollback en caso de error
            try:
                self.pg_connection.rollback()
            except:
                pass
                
            # Fallback a método legacy
            print(f"[CONTADOR_ATOMICO] Usando fallback legacy para patrón: {patron_base}")
            return self._obtener_consecutivo_legacy(patron_base)
    
    def _obtener_consecutivo_legacy(self, patron_base):
        """Método legacy de consecutivos (fallback)"""
        try:
            cursor = self.pg_connection.cursor()
            
            # Usar FOR UPDATE para prevenir race conditions
            query = """
                SELECT numero_cotizacion FROM cotizaciones 
                WHERE numero_cotizacion LIKE %s 
                ORDER BY numero_cotizacion DESC
                FOR UPDATE;
            """
            
            # Buscar cotizaciones que coincidan con el patrón
            patron_sql = f"{patron_base}%"
            cursor.execute(query, (patron_sql,))
            resultados = cursor.fetchall()
            
            # Fix #2: Usar regex para extraer el consecutivo en vez de índice por segmento
            numeros_existentes = []
            for resultado in resultados:
                numero_cot = resultado['numero_cotizacion']
                if numero_cot.startswith(patron_base):
                    consecutivo = self._extraer_consecutivo(numero_cot)
                    if consecutivo is not None:
                        numeros_existentes.append(consecutivo)
            
            cursor.close()
            
            # Encontrar el siguiente número disponible
            if not numeros_existentes:
                siguiente = 1
            else:
                siguiente = max(numeros_existentes) + 1
            
            print(f"[CONSECUTIVO_LEGACY] Números existentes: {sorted(numeros_existentes)}")
            print(f"[CONSECUTIVO_LEGACY] Siguiente: {siguiente}")
            
            return siguiente
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[CONSECUTIVO_LEGACY] Error: {error_msg}")
            # Fallback a modo offline
            return self._obtener_consecutivo_offline(patron_base)
    
    def _obtener_consecutivo_offline(self, patron_base):
        """Obtener consecutivo usando contadores JSON (modo offline) - Sincronizado con Supabase"""
        try:
            data = self._cargar_datos_offline()
            
            # Inicializar sección de contadores si no existe
            if "contadores" not in data:
                data["contadores"] = {}
            
            contadores = data["contadores"]
            
            print(f"[CONTADOR_OFFLINE] Obteniendo siguiente para patrón: '{patron_base}'")
            
            # Obtener y incrementar contador para este patrón
            if patron_base in contadores:
                siguiente = contadores[patron_base]["ultimo_numero"] + 1
                contadores[patron_base]["ultimo_numero"] = siguiente
                contadores[patron_base]["updated_at"] = datetime.now().isoformat()
                print(f"[CONTADOR_OFFLINE] Incrementado contador existente: {siguiente-1} -> {siguiente}")
            else:
                # Nuevo patrón: analizar cotizaciones existentes para sincronizar
                print(f"[CONTADOR_OFFLINE] Nuevo patrón, analizando cotizaciones existentes...")
                
                cotizaciones = data.get("cotizaciones", [])
                # Fix #2: Usar regex para extraer el consecutivo en vez de índice por segmento
                numeros_existentes = []

                for cotizacion in cotizaciones:
                    numero_cot = cotizacion.get("numeroCotizacion", "")
                    if numero_cot.startswith(patron_base):
                        consecutivo = self._extraer_consecutivo(numero_cot)
                        if consecutivo is not None:
                            numeros_existentes.append(consecutivo)
                
                # Establecer contador basado en máximo existente
                if numeros_existentes:
                    ultimo_usado = max(numeros_existentes)
                    siguiente = ultimo_usado + 1
                    print(f"[CONTADOR_OFFLINE] Números existentes: {sorted(numeros_existentes)}, máximo: {ultimo_usado}")
                else:
                    siguiente = 1
                    print(f"[CONTADOR_OFFLINE] No hay números existentes, iniciando en 1")
                
                # Crear entrada de contador
                contadores[patron_base] = {
                    "ultimo_numero": siguiente,
                    "descripcion": f"Contador offline para {patron_base}",
                    "created_at": datetime.now().isoformat(),
                    "updated_at": datetime.now().isoformat()
                }
            
            # Guardar datos actualizados
            if self._guardar_datos_offline(data):
                print(f"[CONTADOR_OFFLINE] Número asignado: {siguiente} para patrón '{patron_base}'")
                return siguiente
            else:
                print(f"[CONTADOR_OFFLINE] Error guardando contador, usando fallback")
                return self._obtener_consecutivo_fallback(patron_base)
            
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[CONTADOR_OFFLINE] Error: {error_msg}")
            return self._obtener_consecutivo_fallback(patron_base)
    
    def _obtener_consecutivo_fallback(self, patron_base):
        """Último recurso: generar número usando timestamp"""
        try:
            timestamp = int(time.time())
            # Usar últimos 4 dígitos del timestamp como número
            siguiente = timestamp % 10000
            if siguiente == 0:
                siguiente = 1
            
            print(f"[CONTADOR_FALLBACK] Número generado: {siguiente} para patrón '{patron_base}'")
            return siguiente
            
        except Exception:
            print(f"[CONTADOR_FALLBACK] Error crítico, usando 1")
            return 1
    
    def verificar_numero_unico(self, numero_cotizacion):
        """
        Verifica que un número de cotización no exista ya en la base de datos
        Devuelve True si es único, False si ya existe
        """
        try:
            if self.modo_offline:
                data = self._cargar_datos_offline()
                cotizaciones = data.get("cotizaciones", [])
                for cot in cotizaciones:
                    if cot.get("numeroCotizacion") == numero_cotizacion:
                        return False
                return True
            else:
                try:
                    cursor = self.pg_connection.cursor()
                    cursor.execute("""
                        SELECT COUNT(*) as total FROM cotizaciones 
                        WHERE numero_cotizacion = %s;
                    """, (numero_cotizacion,))
                    count = cursor.fetchone()['total']
                    cursor.close()
                    return count == 0
                except Exception as e:
                    print(f"[VERIFICAR_UNICO] Error en Supabase: {safe_str(e)}")
                    # Fallback a offline
                    data = self._cargar_datos_offline()
                    cotizaciones = data.get("cotizaciones", [])
                    for cot in cotizaciones:
                        if cot.get("numeroCotizacion") == numero_cotizacion:
                            return False
                    return True
                    
        except Exception as e:
            error_msg = safe_str(e)
            print(f"[VERIFICAR_UNICO] Error: {error_msg}")
            return True  # Si hay error, asumir que es único para no bloquear
    
    def sincronizar_bidireccional(self) -> dict:
        """
        Sincronización bidireccional mejorada: JSON ↔ Supabase PostgreSQL
        Adaptado de la lógica original de MongoDB para múltiples dispositivos
        
        Estrategia:
        1. JSON a Supabase: Subir cambios locales
        2. Supabase a JSON: Descargar cambios remotos  
        3. Resolución de conflictos: Last-write-wins basado en timestamp
        
        Returns:
            Dict con resultado detallado de la sincronización
        """
        if self.modo_offline:
            return {
                "success": False,
                "error": "Supabase no disponible - en modo offline",
                "subidas": 0,
                "descargas": 0,
                "conflictos": 0
            }
        
        print("[SYNC_BIDIRECCIONAL] Iniciando sincronización bidireccional...")
        
        try:
            # Cargar datos JSON local
            datos_offline = self._cargar_datos_offline()
            cotizaciones_json = {cot.get("numeroCotizacion"): cot for cot in datos_offline.get("cotizaciones", []) if cot.get("numeroCotizacion")}
            
            # Obtener todas las cotizaciones de Supabase PostgreSQL
            cotizaciones_supabase = {}
            try:
                cursor = self.pg_connection.cursor()
                cursor.execute("SELECT * FROM cotizaciones ORDER BY numero_cotizacion;")
                resultados = cursor.fetchall()
                
                for row in resultados:
                    # Reconstruir estructura de cotización desde PostgreSQL
                    numero = row['numero_cotizacion']
                    cotizacion = {
                        'numeroCotizacion': numero,
                        'datosGenerales': row['datos_generales'],  # JSONB field
                        'items': row['items'],  # JSONB field
                        'revision': row['revision'],
                        'version': row['version'],
                        'timestamp': row['timestamp'],
                        'fechaCreacion': row['fecha_creacion'].isoformat() if row['fecha_creacion'] else None,
                        'usuario': row['usuario'],
                        'observaciones': row['observaciones'],
                        'id': row['id']
                    }
                    cotizaciones_supabase[numero] = cotizacion
                
                cursor.close()
                print(f"[SYNC] Supabase: {len(cotizaciones_supabase)} cotizaciones")
            except Exception as e:
                print(f"[SYNC] Error leyendo Supabase: {e}")
                return {"success": False, "error": str(e)}
            
            print(f"[SYNC] JSON local: {len(cotizaciones_json)} cotizaciones")
            
            # Contadores
            subidas = 0      # JSON a Supabase
            descargas = 0    # Supabase a JSON  
            conflictos = 0   # Resueltos por timestamp
            errores = 0
            
            # FASE 1: JSON a Supabase (subir cambios locales)
            print("[SYNC_FASE_1] JSON a Supabase")
            
            for numero, cot_json in cotizaciones_json.items():
                try:
                    cot_supabase = cotizaciones_supabase.get(numero)
                    
                    if not cot_supabase:
                        # No existe en Supabase, subir
                        cot_limpia = self._limpiar_cotizacion_para_supabase(cot_json)
                        resultado_guardado = self._guardar_cotizacion_supabase(cot_limpia)
                        
                        if resultado_guardado.get("success"):
                            subidas += 1
                            print(f"[SUBIDA] Nueva: {numero}")
                        else:
                            print(f"[SUBIDA_ERROR] {numero}: {resultado_guardado.get('error', 'Error desconocido')}")
                            errores += 1
                        
                    else:
                        # Existe en ambos, verificar timestamps
                        ts_json = cot_json.get("timestamp", 0)
                        ts_supabase = cot_supabase.get("timestamp", 0)
                        
                        if ts_json > ts_supabase:
                            # JSON más reciente, actualizar Supabase
                            cot_limpia = self._limpiar_cotizacion_para_supabase(cot_json)
                            
                            # Actualizar en Supabase usando UPDATE
                            cursor = self.pg_connection.cursor()
                            cursor.execute("""
                                UPDATE cotizaciones 
                                SET datos_generales = %s, items = %s, revision = %s, 
                                    version = %s, timestamp = %s, usuario = %s, 
                                    observaciones = %s, updated_at = NOW()
                                WHERE numero_cotizacion = %s
                            """, (
                                Json(cot_limpia['datosGenerales']),
                                Json(cot_limpia['items']),
                                cot_limpia['revision'],
                                cot_limpia['version'],
                                cot_limpia['timestamp'],
                                cot_limpia.get('usuario'),
                                cot_limpia.get('observaciones'),
                                numero
                            ))
                            self.pg_connection.commit()
                            cursor.close()
                            
                            subidas += 1
                            conflictos += 1
                            print(f"[CONFLICTO] JSON más reciente: {numero}")
                            
                except Exception as e:
                    print(f"[SUBIDA_ERROR] {numero}: {e}")
                    errores += 1
            
            # FASE 2: Supabase a JSON (descargar cambios remotos)  
            print("[SYNC_FASE_2] Supabase a JSON")
            
            cotizaciones_json_actualizadas = cotizaciones_json.copy()
            
            for numero, cot_supabase in cotizaciones_supabase.items():
                try:
                    cot_json = cotizaciones_json.get(numero)
                    
                    if not cot_json:
                        # No existe en JSON, descargar
                        cot_limpia = self._limpiar_cotizacion_para_json(cot_supabase)
                        cotizaciones_json_actualizadas[numero] = cot_limpia
                        descargas += 1
                        print(f"[DESCARGA] Nueva: {numero}")
                        
                    else:
                        # Existe en ambos, verificar timestamps
                        ts_json = cot_json.get("timestamp", 0)
                        ts_supabase = cot_supabase.get("timestamp", 0)
                        
                        if ts_supabase > ts_json:
                            # Supabase más reciente, actualizar JSON
                            cot_limpia = self._limpiar_cotizacion_para_json(cot_supabase)
                            cotizaciones_json_actualizadas[numero] = cot_limpia
                            descargas += 1
                            conflictos += 1
                            print(f"[CONFLICTO] Supabase más reciente: {numero}")
                            
                except Exception as e:
                    print(f"[DESCARGA_ERROR] {numero}: {e}")
                    errores += 1
            
            # FASE 3: Guardar JSON actualizado
            if descargas > 0:
                print("[SYNC_FASE_3] Guardando JSON actualizado...")
                datos_offline["cotizaciones"] = list(cotizaciones_json_actualizadas.values())
                datos_offline["ultima_sincronizacion"] = datetime.now().isoformat()
                datos_offline["sincronizaciones"] = datos_offline.get("sincronizaciones", 0) + 1
                
                self._guardar_datos_offline(datos_offline)
            
            resultado = {
                "success": True,
                "timestamp": datetime.now().isoformat(),
                "subidas": subidas,      # JSON a Supabase
                "descargas": descargas,  # Supabase a JSON
                "conflictos": conflictos,
                "errores": errores,
                "total_json": len(cotizaciones_json_actualizadas),
                "total_supabase": len(cotizaciones_supabase),
                "mensaje": f"Sincronización completada: subidas:{subidas} descargas:{descargas} conflictos:{conflictos} errores:{errores}"
            }
            
            print(f"[SYNC_RESULTADO] {resultado['mensaje']}")
            return resultado
            
        except Exception as e:
            error_msg = f"Error en sincronización bidireccional: {safe_str(e)}"
            print(f"[SYNC_ERROR] {error_msg}")
            return {"success": False, "error": error_msg}
    
    def _limpiar_cotizacion_para_supabase(self, cotizacion: dict) -> dict:
        """Limpia cotización para insertar en Supabase PostgreSQL"""
        cot_limpia = cotizacion.copy()
        
        # Remover campos específicos del JSON offline que no van a Supabase
        campos_a_remover = ["id", "respaldo_de_mongodb", "fecha_respaldo", "sincronizada", "fecha_sincronizacion"]
        for campo in campos_a_remover:
            cot_limpia.pop(campo, None)
        
        # Asegurar estructura correcta para Supabase
        if 'datosGenerales' not in cot_limpia:
            cot_limpia['datosGenerales'] = {}
        if 'items' not in cot_limpia:
            cot_limpia['items'] = []
        
        # Valores por defecto
        cot_limpia.setdefault('revision', 1)
        cot_limpia.setdefault('version', '1.0.0')
        cot_limpia.setdefault('timestamp', int(time.time() * 1000))
        
        return cot_limpia
    
    def _limpiar_cotizacion_para_json(self, cotizacion: dict) -> dict:
        """Limpia cotización para insertar en JSON offline"""
        cot_limpia = cotizacion.copy()
        
        # Convertir ID de Supabase a string si existe
        if "id" in cot_limpia:
            cot_limpia["_id"] = str(cot_limpia["id"])
        
        # Marcar como sincronizada
        cot_limpia["sincronizada"] = True
        cot_limpia["fecha_sincronizacion"] = datetime.now().isoformat()
        
        # Asegurar que fechaCreacion sea string si es datetime
        if "fechaCreacion" in cot_limpia and hasattr(cot_limpia["fechaCreacion"], "isoformat"):
            cot_limpia["fechaCreacion"] = cot_limpia["fechaCreacion"].isoformat()
        
        return cot_limpia
    
    # ──────────────────────────────────────────────────────────
    # EDICIÓN MENOR (sin nueva revisión)
    # ──────────────────────────────────────────────────────────

    # Campos que se pueden corregir sin generar revisión
    CAMPOS_EDICION_MENOR = {
        'datosGenerales': {'atencionA', 'contacto', 'comentariosInternos', 'proyecto'},
        'condiciones': {'tiempoEntrega', 'entregaEn', 'comentarios', 'moneda', 'tipoCambio', 'terminos'},
        'items': {'descripcion', 'notas'},
        # textoIntroductorio se permite a nivel raíz (no anidado en datosGenerales)
        # para preservar el texto IA entre ediciones menores
        # proyecto, moneda, tipoCambio, terminos: añadidos para edición completa sin nueva revisión
    }

    # Campos permitidos cuando el frontend envía items COMPLETOS (con materiales, precios, etc.)
    CAMPOS_ITEM_COMPLETO = {
        'descripcion', 'notas', 'materiales', 'otrosMateriales',
        'cantidad', 'uom', 'transporte', 'instalacion', 'seguridad', 'descuento',
        'subtotalMateriales', 'subtotalOtros', 'costoUnidad', 'total'
    }

    def validar_campos_edicion_menor(self, parche: dict) -> tuple:
        """
        Verifica que el parche solo contenga campos de la whitelist.
        Retorna (True, '') si es válido, (False, mensaje) si no.

        Soporta dos modos de items:
        - Modo texto: solo descripcion/notas (corrección de typos)
        - Modo completo: materiales, precios, subtotales, etc. (corrección de precios/materiales)
        """
        dg = parche.get('datosGenerales', {})
        prohibidos_dg = set(dg.keys()) - self.CAMPOS_EDICION_MENOR['datosGenerales']
        if prohibidos_dg:
            return False, f"Campos no permitidos en datosGenerales: {prohibidos_dg}"

        cond = parche.get('condiciones', {})
        prohibidos_cond = set(cond.keys()) - self.CAMPOS_EDICION_MENOR['condiciones']
        if prohibidos_cond:
            return False, f"Campos no permitidos en condiciones: {prohibidos_cond}"

        for i, item in enumerate(parche.get('items', [])):
            # Detectar si es modo texto (solo descripcion/notas) o modo completo
            item_keys = set(item.keys())
            es_modo_texto = item_keys.issubset(self.CAMPOS_EDICION_MENOR['items'])
            es_modo_completo = item_keys.issubset(self.CAMPOS_ITEM_COMPLETO)

            if not es_modo_texto and not es_modo_completo:
                prohibidos = item_keys - self.CAMPOS_EDICION_MENOR['items'] - self.CAMPOS_ITEM_COMPLETO
                if prohibidos:
                    return False, f"Campos no permitidos en ítem {i}: {prohibidos}"

        return True, ''

    def _regenerar_numero_por_proyecto(self, numero_actual: str, nuevo_proyecto: str) -> str:
        """
        Regenera el número de cotización reemplazando el segmento del proyecto.
        Formato: CLIENTE-<CODIGO>-VENDOR-###-R#-PROYECTO
        El proyecto es el último segmento después de -R#-.
        """
        import re as _re
        # Normalizar el nuevo proyecto (misma lógica que generar_numero_automatico)
        proyecto_norm = safe_str(nuevo_proyecto)
        proyecto_norm = unicodedata.normalize('NFKD', proyecto_norm).encode('ASCII', 'ignore').decode('ASCII').upper()
        proyecto_norm = _re.sub(r'[^A-Z0-9 ]', '', proyecto_norm)
        proyecto_norm = ' '.join(proyecto_norm.split())[:50]

        # Reemplazar el último segmento (proyecto) en el número
        # El formato es: PREFIJO-R#-PROYECTO
        # Buscar el último -R#- y reemplazar todo lo que sigue
        nuevo_numero = _re.sub(r'^(.*-R\d+-).*$', rf'\1{proyecto_norm}', numero_actual)

        print(f"[EDICION_MENOR] Número regenerado: {numero_actual} → {nuevo_numero}")
        return nuevo_numero

    def _eliminar_cotizacion_por_numero(self, numero_cotizacion: str) -> bool:
        """
        Elimina una cotización por su número en las 3 capas.
        Usado cuando el proyecto cambia y el número viejo queda huérfano.
        """
        eliminado = False
        try:
            # Capa 1: SDK REST
            if self.supabase_client:
                try:
                    result = self.supabase_client.table('cotizaciones').delete().eq('numero_cotizacion', numero_cotizacion).execute()
                    if hasattr(result, 'data') and result.data:
                        print(f"[ELIMINAR] SDK REST: {numero_cotizacion} eliminada")
                        eliminado = True
                except Exception as e:
                    print(f"[ELIMINAR] SDK REST falló: {safe_str(e)}")

            # Capa 2: PostgreSQL directo
            if not eliminado and self.postgresql_disponible:
                try:
                    cursor = self.pg_connection.cursor()
                    cursor.execute("DELETE FROM cotizaciones WHERE numero_cotizacion = %s", (numero_cotizacion,))
                    self.pg_connection.commit()
                    cursor.close()
                    print(f"[ELIMINAR] PostgreSQL: {numero_cotizacion} eliminada")
                    eliminado = True
                except Exception as e:
                    print(f"[ELIMINAR] PostgreSQL falló: {safe_str(e)}")

            # Capa 3: JSON offline
            try:
                data = self._cargar_datos_offline()
                cotizaciones = data.get('cotizaciones', [])
                data['cotizaciones'] = [c for c in cotizaciones if c.get('numeroCotizacion') != numero_cotizacion]
                self._guardar_datos_offline(data)
                print(f"[ELIMINAR] JSON: {numero_cotizacion} eliminada")
                eliminado = True
            except Exception as e:
                print(f"[ELIMINAR] JSON falló: {safe_str(e)}")

        except Exception as e:
            print(f"[ELIMINAR] Error general: {safe_str(e)}")

        return eliminado

    def _clasificar_tipo_edicion(self, campos_modificados: list, items_patch: list) -> str:
        """
        Clasifica el tipo de edición según los campos modificados.
        Retorna: 'texto', 'precios', 'materiales', 'proyecto', 'condiciones', 'mixta'
        """
        tipos = set()
        for campo in campos_modificados:
            if 'proyecto' in campo.lower():
                tipos.add('proyecto')
            elif 'precio' in campo.lower() or 'subtotal' in campo.lower() or 'total' in campo.lower():
                tipos.add('precios')
            elif 'material' in campo.lower():
                tipos.add('materiales')
            elif 'condiciones.' in campo.lower():
                tipos.add('condiciones')
            elif 'imagen' in campo.lower():
                tipos.add('imagen')
            else:
                tipos.add('texto')

        # Detectar cambios en materiales por diferencia de cantidad
        if items_patch:
            for item in items_patch:
                mats = item.get('materiales', [])
                otros = item.get('otrosMateriales', [])
                if len(mats) > 0 or len(otros) > 0:
                    # Viene con estructura de materiales → posible cambio de precios/materiales
                    if 'precios' not in tipos and 'materiales' not in tipos:
                        tipos.add('precios')  # asumir que si mandan materiales es por cambio en ellos

        if len(tipos) >= 3:
            return 'mixta'
        return tipos.pop() if len(tipos) == 1 else 'mixta'

    def _recalcular_totales_items(self, items: list) -> list:
        """
        Recalcula los totales de cada ítem sumando los subtotales de materiales
        que el frontend ya calculó correctamente (normales y por peso).
        NO recalcula subtotales individuales — confía en el frontend.
        """
        for item in items:
            # Sumar subtotales de materiales (frontend ya los calculó)
            subtotal_mat = 0.0
            for mat in item.get('materiales', []):
                try:
                    subtotal_mat += float(mat.get('subtotal', 0))
                except (ValueError, TypeError):
                    pass
            item['subtotalMateriales'] = round(subtotal_mat, 2)

            # Sumar subtotales de otros materiales (frontend ya los calculó)
            subtotal_otros = 0.0
            for otro in item.get('otrosMateriales', []):
                try:
                    subtotal_otros += float(otro.get('subtotal', 0))
                except (ValueError, TypeError):
                    pass
            item['subtotalOtros'] = round(subtotal_otros, 2)

            # Calcular total del ítem
            subtotal_base = subtotal_mat + subtotal_otros
            try:
                transporte = float(item.get('transporte', 0))
            except (ValueError, TypeError):
                transporte = 0.0
            try:
                instalacion = float(item.get('instalacion', 0))
            except (ValueError, TypeError):
                instalacion = 0.0
            try:
                seguridad = float(item.get('seguridad', 0))
            except (ValueError, TypeError):
                seguridad = 0.0
            try:
                descuento = float(item.get('descuento', 0))
            except (ValueError, TypeError):
                descuento = 0.0

            total_antes_descuento = subtotal_base + transporte + instalacion + seguridad
            item['total'] = round(total_antes_descuento - descuento, 2)

            # Mantener costoUnidad si existe
            if 'costoUnidad' not in item or not item.get('costoUnidad'):
                item['costoUnidad'] = item['total']

        return items

    def _folio_es_de_otra_compania(self, numero_cotizacion: str, company_id) -> bool:
        """True si el folio ya existe y no es de company_id.

        Un folio inexistente no bloquea el alta. Un folio con company_id
        NULL se trata como ajeno (no se reescribe). También bloquea cuando
        el dueño no coincide o la petición no trae compañía.
        """
        try:
            existente = self.obtener_cotizacion(numero_cotizacion)
        except Exception as e:
            print(f"[GUARDAR] No se pudo verificar dueño de '{numero_cotizacion}': {e}")
            return False
        if not existente or not existente.get("encontrado"):
            return False
        owner = (existente.get("item") or {}).get("company_id")
        if not owner or not company_id:
            return True
        return not _company_ids_iguales(owner, company_id)

    def edicion_menor_cotizacion(self, numero_cotizacion: str, parche: dict, usuario: str = '', company_id: str = None) -> dict:
        """
        Aplica correcciones a una cotización sin generar nueva revisión.
        Soporta:
        - Corrección de texto (typos, ortografía) — modo original
        - Cambio de proyecto (regenera número de cotización)
        - Cambio de precios, materiales, items completos
        - Cambio de condiciones financieras (moneda, tipoCambio, terminos)
        """
        try:
            # 1. Validar whitelist
            valido, mensaje_error = self.validar_campos_edicion_menor(parche)
            if not valido:
                return {'success': False, 'error': mensaje_error}

            # 2. Obtener cotización actual
            resultado = self.obtener_cotizacion(numero_cotizacion)
            if not resultado.get('encontrado'):
                return {'success': False, 'error': f'Cotización no encontrada: {numero_cotizacion}'}

            cotizacion = resultado['item']
            # Defensa en profundidad: si la ruta pasó la compañía de la sesión,
            # no aplicar el parche sobre el folio de otro tenant.
            if company_id is not None and not _company_ids_iguales(cotizacion.get("company_id"), company_id):
                return {"success": False, "error": "Cotización no encontrada"}
            campos_modificados = []
            proyecto_cambiado = False
            viejo_numero = numero_cotizacion
            items_reemplazo_completo = False

            # SALVAGUARDA: merge de condiciones históricas
            dg_cond = cotizacion.get('datosGenerales', {})
            if isinstance(dg_cond, dict) and 'condiciones' in dg_cond:
                cond_embebidas = dg_cond.get('condiciones', {}) or {}
                if isinstance(cond_embebidas, dict):
                    for k, v in cond_embebidas.items():
                        if k not in cotizacion.get('condiciones', {}) or not cotizacion['condiciones'].get(k):
                            cotizacion.setdefault('condiciones', {})[k] = v

            # 3. Aplicar parche en datosGenerales
            dg_patch = parche.get('datosGenerales', {})
            for campo in self.CAMPOS_EDICION_MENOR['datosGenerales']:
                if campo in dg_patch:
                    valor_anterior = cotizacion['datosGenerales'].get(campo)
                    cotizacion['datosGenerales'][campo] = dg_patch[campo]
                    campos_modificados.append(f'datosGenerales.{campo}')

            # 3a. Detectar cambio de proyecto → regenerar número
            if 'proyecto' in dg_patch:
                nuevo_proyecto = dg_patch['proyecto']
                proyecto_actual = cotizacion['datosGenerales'].get('proyecto', '')
                if safe_str(nuevo_proyecto).strip() != safe_str(proyecto_actual).strip():
                    proyecto_cambiado = True
                    nuevo_numero = self._regenerar_numero_por_proyecto(viejo_numero, safe_str(nuevo_proyecto))
                    cotizacion['numeroCotizacion'] = nuevo_numero
                    cotizacion['datosGenerales']['numeroCotizacion'] = nuevo_numero
                    campos_modificados.append(f'numero_cotizacion: {viejo_numero} → {nuevo_numero}')
                    print(f"[EDICION_MENOR] Proyecto cambiado. Número: {viejo_numero} → {nuevo_numero}")

            # 4. Aplicar parche en condiciones (ahora incluye moneda, tipoCambio, terminos)
            cond_patch = parche.get('condiciones', {})
            if 'condiciones' not in cotizacion or not isinstance(cotizacion.get('condiciones'), dict):
                cotizacion['condiciones'] = {}
            for campo in self.CAMPOS_EDICION_MENOR['condiciones']:
                if campo in cond_patch:
                    cotizacion['condiciones'][campo] = cond_patch[campo]
                    campos_modificados.append(f'condiciones.{campo}')

            # Sincronizar aliases de condiciones
            condiciones_actualizadas = cotizacion.get('condiciones') or {}
            if isinstance(condiciones_actualizadas, dict):
                if condiciones_actualizadas.get('terminos') and not condiciones_actualizadas.get('condicionesPago'):
                    condiciones_actualizadas['condicionesPago'] = condiciones_actualizadas['terminos']
                if condiciones_actualizadas.get('condicionesPago') and not condiciones_actualizadas.get('terminos'):
                    condiciones_actualizadas['terminos'] = condiciones_actualizadas['condicionesPago']
                if condiciones_actualizadas.get('comentarios') and not condiciones_actualizadas.get('comentariosAdicionales'):
                    condiciones_actualizadas['comentariosAdicionales'] = condiciones_actualizadas['comentarios']
                if condiciones_actualizadas.get('comentariosAdicionales') and not condiciones_actualizadas.get('comentarios'):
                    condiciones_actualizadas['comentarios'] = condiciones_actualizadas['comentariosAdicionales']

            # 5. Aplicar parche en items — soporte dual (texto o completo)
            items_patch = parche.get('items', [])
            if items_patch:
                # Detectar si es modo texto o modo completo
                primer_item = items_patch[0] if items_patch else {}
                es_modo_completo = bool(
                    set(primer_item.keys()) - self.CAMPOS_EDICION_MENOR['items']
                )

                if es_modo_completo:
                    # Modo completo: reemplazar items y recalcular
                    items_reemplazo_completo = True
                    # Preservar campos que no vienen en el parche pero existen en el original
                    items_procesados = []
                    for i, item_patch in enumerate(items_patch):
                        if i < len(cotizacion.get('items', [])):
                            # Merge: mantener campos del original que no vienen en el parche
                            item_original = dict(cotizacion['items'][i])
                            item_original.update(item_patch)
                            items_procesados.append(item_original)
                        else:
                            # Nuevo ítem (agregado en la edición)
                            items_procesados.append(dict(item_patch))

                    cotizacion['items'] = self._recalcular_totales_items(items_procesados)
                    campos_modificados.append(f'items (completos, {len(items_procesados)} ítems)')
                    print(f"[EDICION_MENOR] Items reemplazados completamente ({len(items_procesados)} ítems), totales recalculados")
                else:
                    # Modo texto: solo descripcion/notas (comportamiento original)
                    for i, item_patch in enumerate(items_patch):
                        if i < len(cotizacion.get('items', [])):
                            for campo in self.CAMPOS_EDICION_MENOR['items']:
                                if campo in item_patch:
                                    cotizacion['items'][i][campo] = item_patch[campo]
                                    campos_modificados.append(f'items[{i}].{campo}')

            # 6. Preservar texto introductorio IA
            if 'textoIntroductorio' in parche and parche['textoIntroductorio']:
                cotizacion['textoIntroductorio'] = parche['textoIntroductorio']
                if 'datosGenerales' not in cotizacion:
                    cotizacion['datosGenerales'] = {}
                cotizacion['datosGenerales']['textoIntroductorio'] = parche['textoIntroductorio']
                campos_modificados.append('textoIntroductorio')

            # 7. Manejar imagen de referencia
            if 'imagenReferenciaProcesada' in parche:
                if 'datosGenerales' not in cotizacion:
                    cotizacion['datosGenerales'] = {}
                if parche['imagenReferenciaProcesada'] is not None:
                    cotizacion['datosGenerales']['imagenReferencia'] = parche['imagenReferenciaProcesada']
                    campos_modificados.append('imagenReferencia')
                else:
                    cotizacion['datosGenerales'].pop('imagenReferencia', None)
                    campos_modificados.append('imagenReferencia (eliminada)')

            if not campos_modificados:
                return {'success': False, 'error': 'No se enviaron campos editables'}

            # 8. Clasificar tipo de edición y registrar auditoría
            tipo_edicion = self._clasificar_tipo_edicion(campos_modificados, items_patch)

            import json as _json
            obs_raw = cotizacion.get('observaciones') or '{}'
            try:
                obs = _json.loads(obs_raw) if isinstance(obs_raw, str) else (obs_raw or {})
            except Exception:
                obs = {}
            if not isinstance(obs, dict):
                obs = {}
            historial = obs.get('ediciones_menores', [])

            entrada_auditoria = {
                'timestamp': datetime.now().isoformat(),
                'usuario': usuario,
                'tipo': tipo_edicion,
                'campos_modificados': campos_modificados,
            }

            # Agregar detalle legible para humanos
            detalle = []
            if proyecto_cambiado:
                detalle.append(f'Proyecto cambiado a "{dg_patch.get("proyecto", "")}"')
            if 'condiciones.moneda' in campos_modificados:
                detalle.append(f'Moneda cambiada a {cond_patch.get("moneda", "")}')
            if 'condiciones.tipoCambio' in campos_modificados:
                detalle.append(f'Tipo de cambio actualizado a {cond_patch.get("tipoCambio", "")}')
            if 'condiciones.terminos' in campos_modificados:
                detalle.append('Términos de pago actualizados')
            if items_reemplazo_completo:
                detalle.append(f'{len(items_patch)} ítems modificados (precios/materiales)')
            elif any('items[' in c for c in campos_modificados):
                detalle.append('Texto de ítems corregido')
            if tipo_edicion == 'imagen':
                detalle.append('Imagen de referencia actualizada')
            if tipo_edicion == 'texto':
                detalle.append('Corrección de texto/typos')

            entrada_auditoria['detalle'] = detalle
            historial.append(entrada_auditoria)
            obs['ediciones_menores'] = historial
            cotizacion['observaciones'] = _json.dumps(obs, ensure_ascii=False)

            # 9. Guardar cotización actualizada
            numero_para_guardar = cotizacion.get('numeroCotizacion', viejo_numero)
            print(f"[EDICION_MENOR] Guardando en: {numero_para_guardar} | tipo: {tipo_edicion} | campos: {campos_modificados}")
            resultado_guardado = self.guardar_cotizacion(
                cotizacion, company_id=company_id or cotizacion.get("company_id")
            )

            # 10. Si proyecto cambió y el guardado fue exitoso, eliminar el registro viejo
            if proyecto_cambiado and resultado_guardado.get('success'):
                print(f"[EDICION_MENOR] Eliminando registro viejo: {viejo_numero}")
                self._eliminar_cotizacion_por_numero(viejo_numero)
                resultado_guardado['proyecto_cambiado'] = True
                resultado_guardado['numero_cotizacion'] = numero_para_guardar
                resultado_guardado['numero_anterior'] = viejo_numero

            return resultado_guardado

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[EDICION_MENOR] Error: {error_msg}")
            return {'success': False, 'error': error_msg}

    def obtener_estado_sincronizacion(self):
        """Obtiene información del estado de sincronización"""
        try:
            datos_offline = self._cargar_datos_offline()
            cotizaciones = datos_offline.get("cotizaciones", [])
            
            total = len(cotizaciones)
            sincronizadas = sum(1 for c in cotizaciones if c.get("sincronizada", False))
            pendientes = total - sincronizadas
            
            return {
                "total": total,
                "sincronizadas": sincronizadas,
                "pendientes": pendientes,
                "ultima_sincronizacion": datos_offline.get("ultima_sincronizacion"),
                "total_sincronizaciones": datos_offline.get("sincronizaciones", 0),
                "modo_offline": self.modo_offline
            }
            
        except Exception as e:
            return {
                "error": safe_str(e),
                "total": 0,
                "sincronizadas": 0,
                "pendientes": 0
            }
    
    # ========================================
    # MÉTODOS DE GESTIÓN DE DRAFTS (BORRADORES)
    # ========================================

    def _drafts_client(self):
        """Cliente Supabase con service_role para la tabla drafts (cacheado).

        Desde la migración v14 el rol anon no tiene acceso a drafts, así que
        SOLO se usa SUPABASE_SERVICE_KEY. Nunca se cae al cliente anon.
        Como service_role se salta RLS, el aislamiento por compañía se aplica
        en cada método de drafts (filtro company_id obligatorio).
        Devuelve None si no se puede crear (el llamador usa el respaldo JSON).
        """
        cliente_cacheado = getattr(self, '_drafts_service_client', None)
        if cliente_cacheado is not None:
            return cliente_cacheado

        service_key = os.getenv('SUPABASE_SERVICE_KEY')
        supabase_url = getattr(self, 'supabase_url', None) or os.getenv('SUPABASE_URL')
        motivo = None
        if not service_key:
            motivo = "SUPABASE_SERVICE_KEY no configurada"
        elif not supabase_url:
            motivo = "SUPABASE_URL no configurada"
        else:
            try:
                self._drafts_service_client = create_client(supabase_url, service_key)
                return self._drafts_service_client
            except Exception as exc:
                # Solo el tipo de error: nunca imprimir la llave ni texto que la contenga
                motivo = f"no se pudo crear el cliente service_role ({type(exc).__name__})"

        if not getattr(self, '_drafts_client_error_printed', False):
            print(f"[DRAFT] ❌ ERROR: {motivo} - los drafts NO se persistirán en Supabase")
            self._drafts_client_error_printed = True
        return None

    def guardar_draft(self, datos: Dict) -> Dict:
        """
        Guarda o actualiza un draft (borrador) de cotización

        Args:
            datos: Diccionario con los datos del draft:
                - vendedor: Iniciales del vendedor
                - datos: {datosGenerales, items, condiciones}
                - draft_id: (opcional) ID para actualizar draft existente

        Returns:
            Dict con success, draft_id, timestamp
        """
        try:
            import uuid
            from datetime import datetime

            vendedor = datos.get('vendedor', 'UNKNOWN')
            datos_draft = datos.get('datos', {})
            draft_id = datos.get('draft_id') or f"draft_{int(time.time() * 1000)}"
            company_id = datos.get('company_id')

            if not company_id:
                print("[DRAFT] ERROR: company_id requerido para guardar draft")
                return {"success": False, "error": "company_id requerido"}

            # Generar nombre automático para el draft
            datos_generales = datos_draft.get('datosGenerales', {})
            cliente = datos_generales.get('cliente', 'Sin cliente')
            proyecto = datos_generales.get('proyecto', 'Sin proyecto')
            numero_cotizacion = datos_generales.get('numeroCotizacion', '')

            # Incluir número de cotización en el nombre si existe
            if numero_cotizacion:
                nombre_draft = f"{numero_cotizacion} - {cliente} - {proyecto}"
            else:
                nombre_draft = f"{cliente} - {proyecto}"

            timestamp = int(time.time() * 1000)
            fecha_actual = datetime.now().isoformat()

            draft_obj = {
                'id': draft_id,
                'vendedor': vendedor,
                'nombre': nombre_draft,
                'datos': datos_draft,
                'company_id': company_id,
                'timestamp': timestamp,
                'fecha_creacion': fecha_actual,
                'ultima_modificacion': fecha_actual
            }

            db_client = self._drafts_client() if not self.modo_offline else None
            persistido_en_supabase = False

            # Intentar guardar en Supabase si está disponible
            if not self.modo_offline and db_client:
                try:
                    print(f"[DRAFT] Guardando draft en Supabase: {draft_id}")

                    # Verificar si el draft ya existe (solo para esta compañía)
                    existing_query = db_client.table('drafts').select('id').eq('id', draft_id)
                    existing_query = existing_query.eq('company_id', company_id)
                    existing = existing_query.execute()

                    if existing.data:
                        # Actualizar draft existente (solo si pertenece a esta compañía)
                        update_query = db_client.table('drafts').update({
                            'nombre': nombre_draft,
                            'datos': datos_draft,
                            'company_id': company_id,
                            'ultima_modificacion': fecha_actual,
                            'timestamp': timestamp
                        }).eq('id', draft_id)
                        update_query = update_query.eq('company_id', company_id)
                        update_query.execute()
                        persistido_en_supabase = True
                        print(f"[DRAFT] Draft actualizado en Supabase: {draft_id}")
                    else:
                        # Insertar nuevo draft
                        db_client.table('drafts').insert(draft_obj).execute()
                        persistido_en_supabase = True
                        print(f"[DRAFT] Draft creado en Supabase: {draft_id}")

                except Exception as supabase_error:
                    print(f"[DRAFT] Error guardando en Supabase: {safe_str(supabase_error)}")
                    print("[DRAFT] Fallback a almacenamiento JSON local")

            # Guardar en JSON local (siempre, como backup)
            try:
                archivo_drafts = os.path.join(os.getcwd(), "drafts_offline.json")

                # Cargar drafts existentes
                if os.path.exists(archivo_drafts):
                    with open(archivo_drafts, 'r', encoding='utf-8') as f:
                        drafts_data = json.load(f)
                else:
                    drafts_data = {"drafts": []}

                # Buscar si el draft ya existe
                draft_encontrado = False
                for i, d in enumerate(drafts_data["drafts"]):
                    if d.get('id') == draft_id:
                        drafts_data["drafts"][i] = draft_obj
                        draft_encontrado = True
                        break

                if not draft_encontrado:
                    drafts_data["drafts"].append(draft_obj)

                # Guardar archivo actualizado
                with open(archivo_drafts, 'w', encoding='utf-8') as f:
                    json.dump(drafts_data, f, ensure_ascii=False, indent=2)

                print(f"[DRAFT] Draft guardado en JSON local: {draft_id}")

            except Exception as json_error:
                print(f"[DRAFT] Error guardando en JSON: {safe_str(json_error)}")
                return {"success": False, "error": safe_str(json_error)}

            if not persistido_en_supabase:
                print(f"[DRAFT] ❌ ERROR CRITICO: draft {draft_id} NO persistido en Supabase")
                return {
                    "success": True,
                    "draft_id": draft_id,
                    "timestamp": timestamp,
                    "nombre": nombre_draft,
                    "persistido": False,
                    "advertencia": "El borrador solo se guardó localmente en el servidor y puede perderse. Avisa al administrador."
                }

            return {
                "success": True,
                "draft_id": draft_id,
                "timestamp": timestamp,
                "nombre": nombre_draft,
                "persistido": True
            }

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[DRAFT] Error guardando draft: {error_msg}")
            return {"success": False, "error": error_msg}

    def listar_drafts(self, vendedor: Optional[str] = None,
                      company_id: Optional[str] = None) -> List[Dict]:
        """
        Lista todos los drafts, filtrados por vendedor y/o compañía.
        """
        try:
            if not company_id:
                print("[DRAFT] ERROR: company_id requerido para listar drafts")
                return []

            drafts = []
            cliente = self._drafts_client() if not self.modo_offline else None

            # Intentar obtener de Supabase si está disponible
            if not self.modo_offline and cliente:
                try:
                    print(f"[DRAFT] Listando drafts desde Supabase")
                    query = cliente.table('drafts').select('*').eq('company_id', company_id)

                    if vendedor:
                        query = query.eq('vendedor', vendedor)

                    response = query.order('ultima_modificacion', desc=True).execute()

                    if response.data:
                        drafts = [{
                            'id': d['id'],
                            'vendedor': d['vendedor'],
                            'nombre': d['nombre'],
                            'tipo': (d.get('datos') or {}).get('tipo', 'full'),
                            'timestamp': d['timestamp'],
                            'fecha_creacion': d['fecha_creacion'],
                            'ultima_modificacion': d['ultima_modificacion']
                        } for d in response.data]
                        print(f"[DRAFT] {len(drafts)} drafts encontrados en Supabase")
                        return drafts

                except Exception as supabase_error:
                    print(f"[DRAFT] Error listando desde Supabase: {safe_str(supabase_error)}")
                    print("[DRAFT] Fallback a JSON local")

            # Fallback a JSON local
            archivo_drafts = os.path.join(os.getcwd(), "drafts_offline.json")

            if not os.path.exists(archivo_drafts):
                print("[DRAFT] No hay drafts en JSON local")
                return []

            with open(archivo_drafts, 'r', encoding='utf-8') as f:
                drafts_data = json.load(f)

            all_drafts = drafts_data.get("drafts", [])

            # Filtrar siempre por company_id y vendedor si se especifica
            drafts = [d for d in all_drafts if d.get('company_id') == company_id]
            if vendedor:
                drafts = [d for d in drafts if d.get('vendedor') == vendedor]

            # Ordenar por timestamp descendente
            drafts.sort(key=lambda x: x.get('timestamp', 0), reverse=True)

            # Devolver solo metadatos (sin datos completos)
            result = [{
                'id': d['id'],
                'vendedor': d['vendedor'],
                'nombre': d['nombre'],
                'tipo': (d.get('datos') or {}).get('tipo', 'full'),
                'timestamp': d['timestamp'],
                'fecha_creacion': d.get('fecha_creacion', ''),
                'ultima_modificacion': d.get('ultima_modificacion', '')
            } for d in drafts]

            print(f"[DRAFT] {len(result)} drafts encontrados en JSON local")
            return result

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[DRAFT] Error listando drafts: {error_msg}")
            return []

    def obtener_draft(self, draft_id: str, company_id: Optional[str] = None) -> Optional[Dict]:
        """
        Obtiene los datos completos de un draft específico

        Args:
            draft_id: ID del draft a obtener

        Returns:
            Dict con todos los datos del draft o None si no se encuentra
        """
        try:
            if not company_id:
                print("[DRAFT] ERROR: company_id requerido para obtener draft")
                return None

            cliente = self._drafts_client() if not self.modo_offline else None

            # Intentar obtener de Supabase si está disponible
            if not self.modo_offline and cliente:
                try:
                    print(f"[DRAFT] Obteniendo draft desde Supabase: {draft_id}")
                    query = cliente.table('drafts').select('*').eq('id', draft_id).eq('company_id', company_id)
                    response = query.execute()

                    if response.data:
                        draft = response.data[0]
                        print(f"[DRAFT] Draft encontrado en Supabase: {draft_id}")
                        return draft

                except Exception as supabase_error:
                    print(f"[DRAFT] Error obteniendo desde Supabase: {safe_str(supabase_error)}")
                    print("[DRAFT] Fallback a JSON local")

            # Fallback a JSON local
            archivo_drafts = os.path.join(os.getcwd(), "drafts_offline.json")

            if not os.path.exists(archivo_drafts):
                print(f"[DRAFT] Archivo JSON no existe: {draft_id}")
                return None

            with open(archivo_drafts, 'r', encoding='utf-8') as f:
                drafts_data = json.load(f)

            all_drafts = drafts_data.get("drafts", [])

            for draft in all_drafts:
                if draft.get('id') == draft_id and draft.get('company_id') == company_id:
                    print(f"[DRAFT] Draft encontrado en JSON local: {draft_id}")
                    return draft

            print(f"[DRAFT] Draft no encontrado: {draft_id}")
            return None

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[DRAFT] Error obteniendo draft: {error_msg}")
            return None

    def eliminar_drafts_por_numero_cotizacion(self, numero_cotizacion: str, company_id: Optional[str] = None) -> Dict:
        """
        Elimina todos los drafts asociados a un número de cotización

        Args:
            numero_cotizacion: Número de cotización para buscar drafts relacionados

        Returns:
            Dict con success, cantidad de drafts eliminados
        """
        try:
            if not company_id:
                print("[DRAFT] ERROR: company_id requerido para eliminar por número de cotización")
                return {"success": False, "error": "company_id requerido"}

            error_msg = f"[DRAFT] Eliminando drafts para cotización: {numero_cotizacion}"
            print(error_msg)

            drafts_eliminados = 0
            cliente = self._drafts_client() if not self.modo_offline else None

            # Intentar eliminar de Supabase si está disponible
            if not self.modo_offline and cliente:
                try:
                    # Buscar drafts que contengan este número de cotización
                    query = cliente.table('drafts').select('*').eq('company_id', company_id)
                    response = query.execute()

                    if response.data:
                        for draft in response.data:
                            datos = draft.get('datos', {})
                            datos_generales = datos.get('datosGenerales', {})
                            numero_draft = datos_generales.get('numeroCotizacion', '')

                            # Si el draft tiene el mismo número de cotización, eliminarlo
                            if numero_draft == numero_cotizacion:
                                cliente.table('drafts').delete().eq('id', draft['id']).eq('company_id', company_id).execute()
                                print(f"[DRAFT] Draft eliminado de Supabase: {draft['id']}")
                                drafts_eliminados += 1

                except Exception as supabase_error:
                    print(f"[DRAFT] Error eliminando de Supabase: {safe_str(supabase_error)}")

            # Eliminar de JSON local también
            archivo_drafts = os.path.join(os.getcwd(), "drafts_offline.json")

            if os.path.exists(archivo_drafts):
                with open(archivo_drafts, 'r', encoding='utf-8') as f:
                    drafts_data = json.load(f)

                all_drafts = drafts_data.get("drafts", [])
                drafts_originales = len(all_drafts)

                # Filtrar drafts que NO tengan este número de cotización
                drafts_filtrados = []
                for d in all_drafts:
                    datos = d.get('datos', {})
                    datos_generales = datos.get('datosGenerales', {})
                    numero_draft = datos_generales.get('numeroCotizacion', '')

                    if numero_draft != numero_cotizacion or (company_id and d.get('company_id') != company_id):
                        drafts_filtrados.append(d)
                    else:
                        print(f"[DRAFT] Draft eliminado de JSON: {d.get('id')}")
                        drafts_eliminados += 1

                if len(drafts_filtrados) < drafts_originales:
                    drafts_data["drafts"] = drafts_filtrados

                    with open(archivo_drafts, 'w', encoding='utf-8') as f:
                        json.dump(drafts_data, f, ensure_ascii=False, indent=2)

            mensaje = f"Eliminados {drafts_eliminados} drafts para cotización {numero_cotizacion}"
            print(f"[DRAFT] {mensaje}")
            return {"success": True, "mensaje": mensaje, "cantidad_eliminada": drafts_eliminados}

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[DRAFT] Error eliminando drafts por número: {error_msg}")
            return {"success": False, "error": error_msg}

    def eliminar_draft(self, draft_id: str, company_id: Optional[str] = None) -> Dict:
        """
        Elimina un draft

        Args:
            draft_id: ID del draft a eliminar

        Returns:
            Dict con success y mensaje
        """
        try:
            if not company_id:
                print("[DRAFT] ERROR: company_id requerido para eliminar draft")
                return {"success": False, "error": "company_id requerido"}

            cliente = self._drafts_client() if not self.modo_offline else None

            # Intentar eliminar de Supabase si está disponible
            if not self.modo_offline and cliente:
                try:
                    print(f"[DRAFT] Eliminando draft de Supabase: {draft_id}")
                    query = cliente.table('drafts').delete().eq('id', draft_id).eq('company_id', company_id)
                    query.execute()
                    print(f"[DRAFT] Draft eliminado de Supabase: {draft_id}")

                except Exception as supabase_error:
                    print(f"[DRAFT] Error eliminando de Supabase: {safe_str(supabase_error)}")
                    print("[DRAFT] Continuando con JSON local")

            # Eliminar de JSON local
            archivo_drafts = os.path.join(os.getcwd(), "drafts_offline.json")

            if os.path.exists(archivo_drafts):
                with open(archivo_drafts, 'r', encoding='utf-8') as f:
                    drafts_data = json.load(f)

                all_drafts = drafts_data.get("drafts", [])
                drafts_filtrados = [
                    d for d in all_drafts
                    if not (d.get('id') == draft_id and d.get('company_id') == company_id)
                ]

                if len(drafts_filtrados) < len(all_drafts):
                    drafts_data["drafts"] = drafts_filtrados

                    with open(archivo_drafts, 'w', encoding='utf-8') as f:
                        json.dump(drafts_data, f, ensure_ascii=False, indent=2)

                    print(f"[DRAFT] Draft eliminado de JSON local: {draft_id}")
                else:
                    print(f"[DRAFT] Draft no encontrado en JSON local: {draft_id}")

            return {"success": True, "mensaje": f"Draft {draft_id} eliminado"}

        except Exception as e:
            error_msg = safe_str(e)
            print(f"[DRAFT] Error eliminando draft: {error_msg}")
            return {"success": False, "error": error_msg}

    def close(self):
        """Cerrar conexiones"""
        if self.pg_connection:
            try:
                self.pg_connection.close()
                print("[SUPABASE] Conexión PostgreSQL cerrada")
            except:
                pass

        # ── Métodos Multi-Tenant (SaaS) ──

    def set_company_context(self, company_id: str = None):
        """Fija app.current_company_id en la conexión PG compartida.

        Sin company_id escribe el UUID nulo (ninguna empresa coincide).
        set_config(..., false) es de sesión. Se confirma con COMMIT porque
        un ROLLBACK posterior de la ruta desharía un SET aún no confirmado
        y dejaría el company_id del request anterior. is_local=true no
        sirve: cada commit/rollback de la ruta abriría una transacción
        nueva sin el GUC.
        """
        valor = str(company_id).strip() if company_id else RLS_DENY_COMPANY_ID
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except Exception:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT set_config('app.current_company_id', %s, false)",
                    (valor,)
                )
                cursor.close()
                # El SET de sesión solo queda firme después del COMMIT.
                self.pg_connection.commit()
                return True
        except Exception as e:
            print(f"[TENANT] Error configurando company context: {e}")
            try:
                if self.pg_connection and not self.pg_connection.closed:
                    self.pg_connection.rollback()
            except Exception:
                pass
        return False

    def get_company_by_id(self, company_id: str) -> Optional[Dict]:
        """Obtiene datos de una compañía por ID. SDK service key primero."""
        # Intento 1: SDK con service key (bypass RLS)
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('companies').select('*').eq('id', company_id).execute()
                if resp.data:
                    return resp.data[0]
        except Exception as e:
            print(f"[TENANT] SDK fallback: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT id, name, slug, codigo, legacy_drive_import, tax_id,
                              address, phone, email,
                              logo_url, primary_color, secondary_color, footer_text,
                              iva_rate, is_active, plan, max_users,
                              stripe_subscription_id
                       FROM public.companies WHERE id = %s""",
                    (company_id,)
                )
                row = cursor.fetchone()
                colnames = [desc[0] for desc in cursor.description] if cursor.description else None
                cursor.close()
                if row:
                    return _row_to_dict(row, colnames)
        except Exception as e:
            print(f"[TENANT] Error get_company_by_id: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return None

    def get_company_by_slug(self, slug: str) -> Optional[Dict]:
        """Obtiene datos de una compañía por slug usando PostgreSQL."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT * FROM public.companies WHERE slug = %s", (slug,)
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    colnames = [desc[0] for desc in cursor.description]
                    return dict(zip(colnames, row))
        except Exception as e:
            print(f"[TENANT] Error get_company_by_slug: {e}")
        return None

    def create_company(self, data: Dict) -> Optional[Dict]:
        """Crea una nueva compañía usando PostgreSQL directo."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                columns = ', '.join(data.keys())
                values = ', '.join(['%s'] * len(data))
                cursor.execute(
                    f"INSERT INTO public.companies ({columns}) VALUES ({values}) RETURNING *",
                    list(data.values())
                )
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                if row:
                    colnames = [desc[0] for desc in cursor.description]
                    return dict(zip(colnames, row))
        except Exception as e:
            print(f"[TENANT] Error create_company: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return None

    def update_company(self, company_id: str, data: Dict) -> Optional[Dict]:
        """Actualiza datos de una compañía usando PostgreSQL directo, con fallback SDK (service key).

        El fallback es importante para el webhook de Stripe: si PostgreSQL está caído,
        el cobro debe seguir activando el plan (el SDK con service key bypassea RLS).
        """
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                set_clause = ', '.join([f"{k} = %s" for k in data.keys()])
                values = list(data.values()) + [company_id]
                cursor.execute(
                    f"UPDATE public.companies SET {set_clause} WHERE id = %s RETURNING *",
                    values
                )
                row = cursor.fetchone()
                colnames = [desc[0] for desc in cursor.description] if cursor.description else None
                self.pg_connection.commit()
                cursor.close()
                if row:
                    return _row_to_dict(row, colnames)
        except Exception as e:
            print(f"[TENANT] Error update_company (PG): {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Fallback: Supabase SDK con service key.
        try:
            service_key = os.getenv('SUPABASE_SERVICE_KEY')
            if self.supabase_url and service_key:
                admin_client = create_client(self.supabase_url, service_key)
                resp = admin_client.table('companies').update(data).eq('id', company_id).execute()
                if getattr(resp, 'data', None):
                    return resp.data[0]
        except Exception as e:
            print(f"[TENANT] Error update_company (SDK): {e}")
        return None

    def consumir_credito_fast_quote(self, company_id: str) -> bool:
        """Descuenta un crédito one-time de Fast Quote de forma atómica.

        ``GREATEST(col - 1, 0)`` y solo si el saldo es > 0, para no bajar de
        cero ni pisar un saldo que otra request ya descontó. Devuelve True si
        se descontó un crédito.

        El SQL vive también en ``migrations/v12_billing_hardening.sql``
        (función ``consumir_credito_fast_quote``) para el fallback por SDK.
        """
        if not company_id:
            return False
        sql = """
            UPDATE public.companies
            SET fast_quote_credits_remaining = GREATEST(
                COALESCE(fast_quote_credits_remaining, 0) - 1, 0
            )
            WHERE id = %s
              AND COALESCE(fast_quote_credits_remaining, 0) > 0
            RETURNING fast_quote_credits_remaining
        """
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except Exception:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(sql, (company_id,))
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                # 0 filas = saldo ya en 0. No caer al SDK: no hay nada que descontar.
                return row is not None
        except Exception as e:
            print(f"[FAST_QUOTE] Error consumir crédito (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass

        try:
            service_key = os.getenv('SUPABASE_SERVICE_KEY')
            if self.supabase_url and service_key:
                admin_client = create_client(self.supabase_url, service_key)
                resp = admin_client.rpc(
                    'consumir_credito_fast_quote',
                    {'p_company_id': str(company_id)},
                ).execute()
                return getattr(resp, 'data', None) is not None
        except Exception as e:
            print(f"[FAST_QUOTE] Error consumir crédito (SDK): {e}")
        return False

    def acreditar_paquete_fast_quote(self, company_id: str, credits: int):
        """Suma un paquete Fast Quote de forma atómica (contador + créditos).

        No lee el saldo en Python: ``pack_count + 1`` y ``credits + N`` corren
        en un solo UPDATE. Devuelve la fila actualizada, o None si falla.

        El mismo incremento está en ``migrations/v12_billing_hardening.sql``
        (función ``acreditar_paquete_fast_quote``) para el fallback por SDK.
        """
        if not company_id:
            return None
        try:
            credits = int(credits)
        except (TypeError, ValueError):
            return None
        if credits < 0:
            return None
        sql = """
            UPDATE public.companies
            SET fast_quote_pack_count = COALESCE(fast_quote_pack_count, 0) + 1,
                fast_quote_credits_remaining = COALESCE(fast_quote_credits_remaining, 0) + %s
            WHERE id = %s
            RETURNING id, fast_quote_pack_count, fast_quote_credits_remaining
        """
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except Exception:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(sql, (credits, company_id))
                row = cursor.fetchone()
                colnames = [desc[0] for desc in cursor.description] if cursor.description else None
                self.pg_connection.commit()
                cursor.close()
                if row:
                    return _row_to_dict(row, colnames)
                # El UPDATE corrió y no había fila: no reintentar por SDK.
                return None
        except Exception as e:
            print(f"[FAST_QUOTE] Error acreditar paquete (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass

        try:
            service_key = os.getenv('SUPABASE_SERVICE_KEY')
            if self.supabase_url and service_key:
                admin_client = create_client(self.supabase_url, service_key)
                resp = admin_client.rpc(
                    'acreditar_paquete_fast_quote',
                    {'p_company_id': str(company_id), 'p_credits': credits},
                ).execute()
                data = getattr(resp, 'data', None)
                if isinstance(data, list):
                    return data[0] if data else None
                if isinstance(data, dict):
                    return data
        except Exception as e:
            print(f"[FAST_QUOTE] Error acreditar paquete (SDK): {e}")
        return None

    def upload_company_logo(self, company_id: str, file_bytes: bytes) -> Optional[str]:
        """Sube el logo de la compañía a Supabase Storage (bucket company-assets).

        Usa el cliente Supabase con service key para bypassear RLS. Sube el archivo
        a `company-assets/{company_id}/logo.png` con content-type `image/png` y
        `upsert`. Devuelve la URL pública del logo, o None si falla (no lanza).
        """
        try:
            from supabase import create_client
            supabase_url = os.getenv('SUPABASE_URL')
            service_key = os.getenv('SUPABASE_SERVICE_KEY')

            if not supabase_url or not service_key:
                print("[TENANT] upload_company_logo: Configuración de Supabase incompleta")
                return None

            if not file_bytes:
                print("[TENANT] upload_company_logo: archivo vacío")
                return None

            admin_client = create_client(supabase_url, service_key)
            file_path = f"company-assets/{company_id}/logo.png"

            bucket = admin_client.storage.from_('company-assets')
            bucket.upload(
                path=file_path,
                file=file_bytes,
                file_options={"content-type": "image/png", "upsert": "true"}
            )

            return bucket.get_public_url(file_path)
        except Exception as e:
            print(f"[TENANT] Error upload_company_logo: {e}")
            return None

    # ── PDFs importados (cotizaciones antiguas) ──────────────────────────
    # Tabla public.imported_pdfs (migración v13). Aislamiento por company_id
    # en cada consulta (la service key bypassea RLS, así que el filtro real es
    # el .eq('company_id', ...) / AND company_id = %s).

    @staticmethod
    def _limpiar_snippet(snippet):
        """Quita etiquetas HTML de ts_headline y recorta a ~200 caracteres.

        El texto proviene de PDFs subidos por el usuario; se escapa en el
        frontend, aquí solo dejamos texto plano seguro.
        """
        if not snippet:
            return ""
        import re as _re
        txt = _re.sub(r'<[^>]+>', '', str(snippet))
        txt = _re.sub(r'\s+', ' ', txt).strip()
        return txt[:200]

    def insertar_pdf_importado(self, company_id, nombre_archivo, storage_path,
                               contenido_texto, num_paginas, hash_contenido,
                               tamanio_bytes, uploaded_by=None):
        """Inserta una fila en imported_pdfs.

        Devuelve {"success": True, "id": ..., "duplicado": False} o
        {"success": True, "duplicado": True} si (company_id, hash) ya existía.
        """
        # 1) PostgreSQL directo (ON CONFLICT → duplicado)
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """
                    INSERT INTO public.imported_pdfs
                        (company_id, nombre_archivo, storage_path, contenido_texto,
                         num_paginas, hash_contenido, tamanio_bytes, uploaded_by)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (company_id, hash_contenido) DO NOTHING
                    RETURNING id
                    """,
                    (company_id, nombre_archivo, storage_path, contenido_texto,
                     num_paginas, hash_contenido, tamanio_bytes, uploaded_by)
                )
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                if row:
                    return {"success": True, "id": str(row['id']), "duplicado": False}
                return {"success": True, "duplicado": True}
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error insert (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass

        # 2) Fallback SDK con service key (bypass RLS)
        try:
            service_key = os.getenv('SUPABASE_SERVICE_KEY')
            if self.supabase_url and service_key:
                admin_client = create_client(self.supabase_url, service_key)
                resp = admin_client.table('imported_pdfs').insert({
                    'company_id': company_id,
                    'nombre_archivo': nombre_archivo,
                    'storage_path': storage_path,
                    'contenido_texto': contenido_texto,
                    'num_paginas': num_paginas,
                    'hash_contenido': hash_contenido,
                    'tamanio_bytes': tamanio_bytes,
                    'uploaded_by': uploaded_by,
                }).execute()
                if getattr(resp, 'data', None):
                    return {"success": True, "id": str(resp.data[0]['id']), "duplicado": False}
                return {"success": True, "duplicado": True}
        except Exception as e:
            msg = str(e).lower()
            if 'duplicate' in msg or 'unique' in msg:
                return {"success": True, "duplicado": True}
            print(f"[IMPORTED_PDFS] Error insert (SDK): {e}")

        return {"success": False, "error": "No se pudo guardar el PDF importado"}

    def _buscar_importados_pg(self, query, company_id, page, per_page, metodo):
        """Búsqueda PG de imported_pdfs. metodo: 'fts' (full-text) o 'trgm' (trigram)."""
        # Empezar siempre desde una transacción limpia (el respaldo llama a este
        # método tras un fallo; sin rollback la transacción queda abortada).
        self.pg_connection.rollback()
        cursor = self.pg_connection.cursor()
        offset = (page - 1) * per_page
        q = (query or '').strip()

        if metodo == 'fts':
            where = ("company_id = %s AND tsv @@ websearch_to_tsquery('spanish', public.f_unaccent(%s))")
            snippet_sql = (
                "ts_headline('spanish', public.f_unaccent(coalesce(contenido_texto,'') || ' ' || nombre_archivo), "
                "websearch_to_tsquery('spanish', public.f_unaccent(%s)), "
                "'MaxFragments=2, MinWords=12, MaxWords=35') AS snippet"
            )
            order = "ts_rank(tsv, websearch_to_tsquery('spanish', public.f_unaccent(%s))) DESC, created_at DESC"
            params = [company_id, q]
            count_params = [company_id, q]
            search_params = [q, company_id, q, q, per_page, offset]
        else:
            where = ("company_id = %s AND public.f_unaccent(coalesce(contenido_texto,'') || ' ' || nombre_archivo) "
                     "ILIKE '%%' || public.f_unaccent(%s) || '%%'")
            snippet_sql = (
                "substring(coalesce(contenido_texto,'') from "
                "greatest(1, strpos(public.f_unaccent(coalesce(contenido_texto,'')), public.f_unaccent(%s)) - 60) for 160) AS snippet"
            )
            order = "created_at DESC"
            params = [company_id, q]
            count_params = [company_id, q]
            search_params = [q, company_id, q, per_page, offset]

        count_query = f"SELECT COUNT(*) AS total FROM public.imported_pdfs WHERE {where}"
        search_query = f"""
            SELECT id, nombre_archivo, num_paginas, tamanio_bytes, created_at, {snippet_sql}
            FROM public.imported_pdfs
            WHERE {where}
            ORDER BY {order}
            LIMIT %s OFFSET %s
        """

        cursor.execute(count_query, count_params)
        total = cursor.fetchone()['total']

        cursor.execute(search_query, search_params)
        rows = cursor.fetchall()
        cursor.close()

        resultados = []
        for row in rows:
            resultados.append({
                'id': str(row['id']),
                'nombre_archivo': row['nombre_archivo'],
                'num_paginas': row['num_paginas'],
                'tamanio_bytes': row['tamanio_bytes'],
                'created_at': row['created_at'].isoformat() if row['created_at'] else None,
                'snippet': self._limpiar_snippet(row.get('snippet')),
            })
        return resultados, total

    def buscar_pdfs_importados(self, query, company_id, page=1, per_page=20):
        """Búsqueda full-text (o trigram para códigos) sobre imported_pdfs.

        Devuelve {"resultados": [...], "total": int, "page": int, "per_page": int,
                  "pages": int, "modo": str}. Nunca selecciona contenido_texto completo.
        """
        query = (query or '').strip()

        # Sin texto de búsqueda → listado simple (sin full-text ni ts_headline).
        if not query:
            rows = self.listar_pdfs_importados(company_id)
            total = len(rows)
            resultados = [
                {
                    'id': r['id'],
                    'nombre_archivo': r.get('nombre_archivo'),
                    'num_paginas': r.get('num_paginas'),
                    'tamanio_bytes': r.get('tamanio_bytes'),
                    'created_at': r.get('created_at'),
                    'snippet': '',
                }
                for r in rows
            ]
            total_pages = (total + per_page - 1) // per_page if per_page > 0 else 0
            return {
                "resultados": resultados,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": total_pages,
                "modo": "online" if not self.modo_offline else "offline",
            }

        resultados = []
        total = 0
        modo = "offline"

        try:
            if not self.modo_offline and self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                # La consulta "parece código" (dígitos/guiones) usa trigram; si no, FTS.
                metodo = 'trgm' if re.search(r'[0-9/\-_.]', query) else 'fts'
                try:
                    resultados, total = self._buscar_importados_pg(query, company_id, page, per_page, metodo)
                    modo = "online"
                    if total == 0 and query:
                        # Respaldo: probar el otro método.
                        alt = 'fts' if metodo == 'trgm' else 'trgm'
                        resultados, total = self._buscar_importados_pg(query, company_id, page, per_page, alt)
                except Exception as pg_error:
                    print(f"[IMPORTED_PDFS] Error búsqueda PG ({metodo}): {pg_error}")
                    if metodo == 'fts':
                        resultados, total = self._buscar_importados_pg(query, company_id, page, per_page, 'trgm')
                    modo = "online"
            else:
                raise Exception("PostgreSQL no disponible")

        except Exception:
            # Fallback SDK REST (ILIKE sobre nombre y contenido, sin full-text)
            if self.supabase_client:
                try:
                    start = (page - 1) * per_page
                    end = start + per_page - 1
                    base = self.supabase_client.table('imported_pdfs').select(
                        'id, nombre_archivo, num_paginas, tamanio_bytes, created_at'
                    ).eq('company_id', company_id)
                    if query:
                        base = base.or_(
                            f"nombre_archivo.ilike.%{query}%,contenido_texto.ilike.%{query}%"
                        )
                    resp = base.order('created_at', desc=True).range(start, end).execute()
                    total_resp = self.supabase_client.table('imported_pdfs').select(
                        'id', count='exact'
                    ).eq('company_id', company_id)
                    if query:
                        total_resp = total_resp.or_(
                            f"nombre_archivo.ilike.%{query}%,contenido_texto.ilike.%{query}%"
                        )
                    total_resp = total_resp.execute()
                    total = total_resp.count or 0
                    for row in (resp.data or []):
                        resultados.append({
                            'id': str(row['id']),
                            'nombre_archivo': row.get('nombre_archivo'),
                            'num_paginas': row.get('num_paginas'),
                            'tamanio_bytes': row.get('tamanio_bytes'),
                            'created_at': row.get('created_at'),
                            'snippet': '',
                        })
                    modo = "sdk_rest"
                except Exception as e:
                    print(f"[IMPORTED_PDFS] Error búsqueda SDK: {e}")

        total_pages = (total + per_page - 1) // per_page if per_page > 0 else 0
        return {
            "resultados": resultados,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": total_pages,
            "modo": modo,
        }

    def listar_pdfs_importados(self, company_id):
        """Lista los PDFs importados de una compañía (admin). Sin contenido."""
        # 1) PG directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """
                    SELECT p.id, p.nombre_archivo, p.num_paginas, p.tamanio_bytes,
                           p.created_at, p.uploaded_by, pr.full_name AS uploaded_by_name
                    FROM public.imported_pdfs p
                    LEFT JOIN public.profiles pr ON pr.id = p.uploaded_by
                    WHERE p.company_id = %s
                    ORDER BY p.created_at DESC
                    """,
                    (company_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                return [
                    {
                        'id': str(r['id']),
                        'nombre_archivo': r['nombre_archivo'],
                        'num_paginas': r['num_paginas'],
                        'tamanio_bytes': r['tamanio_bytes'],
                        'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                        'uploaded_by': str(r['uploaded_by']) if r['uploaded_by'] else None,
                        'uploaded_by_name': r['uploaded_by_name'],
                    }
                    for r in rows
                ]
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error listar (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass

        # 2) SDK REST
        try:
            resp = self.supabase_client.table('imported_pdfs').select(
                'id, nombre_archivo, num_paginas, tamanio_bytes, created_at, uploaded_by'
            ).eq('company_id', company_id).order('created_at', desc=True).execute()
            return [
                {
                    'id': str(r['id']),
                    'nombre_archivo': r.get('nombre_archivo'),
                    'num_paginas': r.get('num_paginas'),
                    'tamanio_bytes': r.get('tamanio_bytes'),
                    'created_at': r.get('created_at'),
                    'uploaded_by': str(r['uploaded_by']) if r.get('uploaded_by') else None,
                    'uploaded_by_name': None,
                }
                for r in (resp.data or [])
            ]
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error listar (SDK): {e}")
        return []

    def contar_pdfs_importados(self, company_id):
        """Número de PDFs importados de una compañía."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT COUNT(*) AS total FROM public.imported_pdfs WHERE company_id = %s",
                    (company_id,)
                )
                total = cursor.fetchone()['total']
                cursor.close()
                return int(total)
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error contar (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass
        try:
            resp = self.supabase_client.table('imported_pdfs').select(
                'id', count='exact'
            ).eq('company_id', company_id).execute()
            return int(resp.count or 0)
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error contar (SDK): {e}")
        return 0

    def existe_hash_pdf_importado(self, company_id, hash_contenido):
        """True si la compañía ya tiene un PDF importado con ese hash."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT 1 FROM public.imported_pdfs WHERE company_id = %s AND hash_contenido = %s LIMIT 1",
                    (company_id, hash_contenido)
                )
                exists = cursor.fetchone() is not None
                cursor.close()
                return exists
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error existe_hash (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass
        try:
            resp = self.supabase_client.table('imported_pdfs').select('id').eq('company_id', company_id).eq('hash_contenido', hash_contenido).limit(1).execute()
            return bool(resp.data)
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error existe_hash (SDK): {e}")
        return False

    def obtener_pdf_importado_storage_path(self, pdf_id, company_id):
        """Devuelve storage_path si el PDF importado pertenece a la compañía, o None."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT storage_path FROM public.imported_pdfs WHERE id = %s AND company_id = %s",
                    (pdf_id, company_id)
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    return row['storage_path']
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error obtener storage_path (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass
        try:
            resp = self.supabase_client.table('imported_pdfs').select('storage_path').eq('id', pdf_id).eq('company_id', company_id).execute()
            if resp.data:
                return resp.data[0].get('storage_path')
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error obtener storage_path (SDK): {e}")
        return None

    def eliminar_pdf_importado(self, pdf_id, company_id):
        """Borra la fila (escopada por company_id) y el objeto en Storage."""
        storage_path = None
        # 1) Localizar storage_path (con scope company_id)
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT storage_path FROM public.imported_pdfs WHERE id = %s AND company_id = %s",
                    (pdf_id, company_id)
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    storage_path = row['storage_path']
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error localizar (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass

        # 2) Borrar fila (PG)
        deleted = False
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "DELETE FROM public.imported_pdfs WHERE id = %s AND company_id = %s",
                    (pdf_id, company_id)
                )
                deleted = cursor.rowcount > 0
                self.pg_connection.commit()
                cursor.close()
        except Exception as e:
            print(f"[IMPORTED_PDFS] Error borrar (PG): {e}")
            try:
                self.pg_connection.rollback()
            except Exception:
                pass

        # 3) Fallback SDK (service key) si PG no borró nada
        if not deleted:
            try:
                service_key = os.getenv('SUPABASE_SERVICE_KEY')
                if self.supabase_url and service_key:
                    admin_client = create_client(self.supabase_url, service_key)
                    resp = admin_client.table('imported_pdfs').delete().eq('id', pdf_id).eq('company_id', company_id).execute()
                    deleted = bool(getattr(resp, 'data', None))
            except Exception as e:
                print(f"[IMPORTED_PDFS] Error borrar (SDK): {e}")

        # 4) Borrar objeto en Storage (best-effort)
        if deleted and storage_path:
            try:
                service_key = os.getenv('SUPABASE_SERVICE_KEY')
                if self.supabase_url and service_key:
                    admin_client = create_client(self.supabase_url, service_key)
                    admin_client.storage.from_('imported-pdfs').remove([storage_path])
            except Exception as e:
                print(f"[IMPORTED_PDFS] Error borrar objeto Storage: {e}")

        return {"success": deleted}

    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        """Obtiene el perfil de usuario con datos de su compañía."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT p.id as user_id, p.company_id, p.full_name, p.role,
                              c.name as company_name, c.slug as company_slug,
                              c.logo_url, c.primary_color, c.secondary_color,
                              c.footer_text, c.iva_rate
                       FROM public.profiles p
                       JOIN public.companies c ON c.id = p.company_id
                       WHERE p.id = %s AND p.is_active = true AND c.is_active = true""",
                    (user_id,)
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    colnames = [desc[0] for desc in cursor.description]
                    return dict(zip(colnames, row))
            # Fallback SDK
            if self.supabase_client:
                resp = self.supabase_client.rpc('get_user_profile', {'user_uuid': user_id}).execute()
                if resp.data:
                    return resp.data[0]
        except Exception as e:
            print(f"[TENANT] Error get_user_profile: {e}")
        return None

    def create_profile(self, user_id: str, company_id: str,
                       full_name: str, role: str = 'seller') -> Optional[Dict]:
        """Crea un perfil de usuario vinculado a una compañía (PostgreSQL directo)."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                self.pg_connection.rollback()
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """INSERT INTO public.profiles (id, company_id, full_name, role)
                       VALUES (%s, %s, %s, %s) RETURNING *""",
                    (user_id, company_id, full_name, role)
                )
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                if row:
                    colnames = [desc[0] for desc in cursor.description]
                    return dict(zip(colnames, row))
        except Exception as e:
            print(f"[TENANT] Error create_profile: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return None

    def get_profiles_by_company(self, company_id: str) -> List[Dict]:
        """Lista perfiles de usuarios de una compañía. SDK service key primero."""
        # Intento 1: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('profiles').select('*').eq('company_id', company_id).order('full_name').execute()
                if resp.data:
                    return resp.data
        except Exception as e:
            print(f"[TENANT] SDK profiles: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT id, company_id, full_name, role, is_active, created_at
                       FROM public.profiles WHERE company_id = %s ORDER BY full_name""",
                    (company_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                # RealDictCursor: cada row ya es un dict.
                return [dict(row) for row in rows]
        except Exception as e:
            print(f"[TENANT] Error get_profiles_by_company: {e}")
        return []

    # ================================================================
    # INVITACIONES (v6) — onboarding autoservicio
    # ================================================================

    def create_invitation(self, company_id: str, email: str, role: str,
                          invited_by: Optional[str] = None) -> Optional[Dict]:
        """Crea una invitación pendiente para un email en la compañía."""
        email = (email or '').strip().lower()
        # Intento 1: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                data = {"company_id": company_id, "email": email, "role": role}
                if invited_by:
                    data["invited_by"] = invited_by
                resp = client.table('invitations').insert(data).execute()
                if resp.data:
                    return resp.data[0]
        except Exception as e:
            print(f"[TENANT] SDK create_invitation: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """INSERT INTO public.invitations (company_id, email, role, invited_by)
                       VALUES (%s, %s, %s, %s) RETURNING *""",
                    (company_id, email, role, invited_by)
                )
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                if row:
                    colnames = [desc[0] for desc in cursor.description]
                    return dict(zip(colnames, row))
        except Exception as e:
            print(f"[TENANT] Error create_invitation: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return None

    def get_pending_invitation_by_email(self, email: str) -> Optional[Dict]:
        """Busca una invitación activa (no aceptada ni revocada) por email."""
        email = (email or '').strip().lower()
        # Intento 1: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('invitations').select('*') \
                    .eq('email', email) \
                    .is_('accepted_at', 'null') \
                    .is_('revoked_at', 'null') \
                    .execute()
                if resp.data:
                    return resp.data[0]
        except Exception as e:
            print(f"[TENANT] SDK get_pending_invitation: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT * FROM public.invitations
                       WHERE lower(email) = lower(%s)
                         AND accepted_at IS NULL AND revoked_at IS NULL
                       ORDER BY created_at DESC LIMIT 1""",
                    (email,)
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    colnames = [desc[0] for desc in cursor.description]
                    return dict(zip(colnames, row))
        except Exception as e:
            print(f"[TENANT] Error get_pending_invitation: {e}")
        return None

    def list_invitations_by_company(self, company_id: str) -> List[Dict]:
        """Lista invitaciones pendientes de una compañía."""
        # Intento 1: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('invitations').select('*') \
                    .eq('company_id', company_id) \
                    .is_('accepted_at', 'null') \
                    .is_('revoked_at', 'null') \
                    .order('created_at', desc=True) \
                    .execute()
                if resp.data is not None:
                    return resp.data
        except Exception as e:
            print(f"[TENANT] SDK list_invitations: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT * FROM public.invitations
                       WHERE company_id = %s AND accepted_at IS NULL AND revoked_at IS NULL
                       ORDER BY created_at DESC""",
                    (company_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                colnames = [desc[0] for desc in cursor.description]
                return [dict(zip(colnames, row)) for row in rows]
        except Exception as e:
            print(f"[TENANT] Error list_invitations: {e}")
        return []

    def accept_invitation(self, invitation_id: str) -> bool:
        """Marca una invitación como aceptada (perfil ya vinculado)."""
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                client.table('invitations').update({
                    'accepted_at': datetime.now().isoformat()
                }).eq('id', invitation_id).execute()
                return True
        except Exception as e:
            print(f"[TENANT] SDK accept_invitation: {e}")

        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "UPDATE public.invitations SET accepted_at = NOW() WHERE id = %s",
                    (invitation_id,)
                )
                self.pg_connection.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[TENANT] Error accept_invitation: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return False

    def revoke_invitation(self, invitation_id: str) -> bool:
        """Revoca (cancela) una invitación pendiente."""
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                client.table('invitations').update({
                    'revoked_at': datetime.now().isoformat()
                }).eq('id', invitation_id).execute()
                return True
        except Exception as e:
            print(f"[TENANT] SDK revoke_invitation: {e}")

        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "UPDATE public.invitations SET revoked_at = NOW() WHERE id = %s",
                    (invitation_id,)
                )
                self.pg_connection.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[TENANT] Error revoke_invitation: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return False

    def count_active_users(self, company_id: str) -> int:
        """Número de usuarios activos de la compañía (perfiles con is_active=true)."""
        return self._contar_usuarios_company(company_id)

    def update_profile_role(self, user_id: str, role: str) -> bool:
        """Actualiza el rol de un perfil (admin/manager/seller)."""
        if role not in ('admin', 'manager', 'seller'):
            return False
        # Intento 1: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                client.table('profiles').update({'role': role}).eq('id', user_id).execute()
                return True
        except Exception as e:
            print(f"[TENANT] SDK update_profile_role: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "UPDATE public.profiles SET role = %s WHERE id = %s",
                    (role, user_id)
                )
                self.pg_connection.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[TENANT] Error update_profile_role: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return False

    def list_users_with_email(self, company_id: str) -> List[Dict]:
        """Lista usuarios de una compañía con su email (join auth.users).

        El email vive en auth.users (Supabase Auth), no en public.profiles.
        Se intenta el join directo en PostgreSQL; si el rol de conexión no puede
        leer auth.users, se cae a Supabase Auth admin y luego a profiles sin email.
        """
        # Intento 1: PostgreSQL directo (join con auth.users)
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT p.id, p.full_name, p.role, p.is_active, p.created_at,
                              u.email
                       FROM public.profiles p
                       LEFT JOIN auth.users u ON u.id = p.id
                       WHERE p.company_id = %s
                       ORDER BY p.full_name""",
                    (company_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                # La conexión usa RealDictCursor: cada row YA es un dict. Convertir
                # con dict(row) evita que zip(colnames, row) itere las KEYS (nombres
                # de columna) en vez de los valores (bug que mostraba 'full_name',
                # 'email', 'role' como valores).
                return [dict(row) for row in rows]
        except Exception as e:
            print(f"[PLATFORM] Error list_users_with_email (PG): {e}")

        # Intento 2: Supabase Auth admin (listar usuarios y cruzar por id)
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                profiles = self.get_profiles_by_company(company_id)
                profile_map = {str(p['id']): p for p in profiles}
                auth_users = client.auth.admin.list_users()
                # compatibilidad: .users (UserList) o lista directa
                if hasattr(auth_users, 'users'):
                    auth_users = auth_users.users
                result = []
                for u in auth_users:
                    uid = getattr(u, 'id', None) or u.get('id')
                    if uid and str(uid) in profile_map:
                        p = profile_map[str(uid)]
                        email = getattr(u, 'email', None) or u.get('email')
                        result.append({
                            'id': uid,
                            'full_name': p.get('full_name'),
                            'role': p.get('role'),
                            'is_active': p.get('is_active'),
                            'created_at': p.get('created_at'),
                            'email': email,
                        })
                return result
        except Exception as e:
            print(f"[PLATFORM] Error list_users_with_email (auth): {e}")

        # Fallback: perfiles sin email
        return self.get_profiles_by_company(company_id)

    def list_companies(self) -> List[Dict]:
        """Lista todas las compañías (panel de plataforma). SDK service key primero."""
        # Intento 1: SDK con service key (bypass RLS)
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('companies').select(
                    'id,name,slug,codigo,plan,is_active,max_users,created_at,'
                    'email,phone,subscription_status,current_period_end,trial_ends_at,'
                    'is_internal,fast_quote_pack_count'
                ).order('name').execute()
                if resp.data is not None:
                    return resp.data
        except Exception as e:
            print(f"[PLATFORM] SDK list_companies: {e}")

        # Intento 2: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT id, name, slug, codigo, plan, is_active, max_users, created_at,
                              email, phone, subscription_status, current_period_end,
                              trial_ends_at, is_internal, fast_quote_pack_count
                       FROM public.companies ORDER BY name"""
                )
                rows = cursor.fetchall()
                cursor.close()
                # RealDictCursor: cada row ya es un dict.
                return [dict(row) for row in rows]
        except Exception as e:
            print(f"[PLATFORM] Error list_companies: {e}")
        return []

    def delete_company(self, company_id: str) -> bool:
        """Elimina una compañía y todos sus datos (usuarios, cotizaciones, PDFs, drafts).

        Usa el cliente Supabase con service key (bypass RLS). Orden de borrado:
        1. Usuarios de auth.users (el cascade de profiles NO borra auth.users).
        2. Tablas con FK a companies SIN ON DELETE CASCADE (cotizaciones,
           pdf_storage, drafts).
        3. La compañía (el cascade borra profiles, invitations, fast_quote_prompt,
           fast_quote_usage y simple_pdf_usage).

        Devuelve True si la compañía se borró, False si algo falló.
        """
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if not url or not key:
                print("[PLATFORM] delete_company: faltan SUPABASE_URL/SERVICE_KEY")
                return False
            client = create_client(url, key)

            # 1. Borrar auth.users de los miembros (no se borran por cascade).
            for p in (self.get_profiles_by_company(company_id) or []):
                uid = p.get('id')
                if not uid:
                    continue
                try:
                    client.auth.admin.delete_user(uid)
                except Exception as e:
                    print(f"[PLATFORM] delete_company: no se pudo borrar auth.user {uid}: {e}")

            # 2. Borrar tablas sin ON DELETE CASCADE.
            for table in ('cotizaciones', 'pdf_storage', 'drafts'):
                try:
                    client.table(table).delete().eq('company_id', company_id).execute()
                except Exception as e:
                    print(f"[PLATFORM] delete_company: error borrando {table}: {e}")

            # 3. Borrar la compañía (cascade sobre el resto).
            resp = client.table('companies').delete().eq('id', company_id).execute()
            return bool(resp.data)
        except Exception as e:
            print(f"[PLATFORM] delete_company: {e}")
            return False

    def delete_user(self, user_id: str) -> bool:
        """Elimina un usuario (perfil + auth.users), sea o no del tenant.

        Usa el cliente Supabase con service key (bypass RLS). Antes de borrar el
        perfil se desvinculan las invitaciones que lo referencian como `invited_by`
        (FK sin ON DELETE). Devuelve True si el perfil se borró.
        """
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if not url or not key:
                print("[PLATFORM] delete_user: faltan SUPABASE_URL/SERVICE_KEY")
                return False
            client = create_client(url, key)

            # 1. Desvincular invitaciones que lo referencian como inviter.
            try:
                client.table('invitations').update({'invited_by': None}).eq(
                    'invited_by', user_id
                ).execute()
            except Exception as e:
                print(f"[PLATFORM] delete_user: error desvinculando invitaciones: {e}")

            # 2. Borrar perfil (y luego auth.user).
            deleted = False
            try:
                resp = client.table('profiles').delete().eq('id', user_id).execute()
                deleted = bool(resp.data)
            except Exception as e:
                print(f"[PLATFORM] delete_user: error borrando perfil {user_id}: {e}")

            try:
                client.auth.admin.delete_user(user_id)
            except Exception as e:
                print(f"[PLATFORM] delete_user: error borrando auth.user {user_id}: {e}")

            return deleted
        except Exception as e:
            print(f"[PLATFORM] delete_user: {e}")
            return False

    def get_company_usage(self, company_id: str) -> Dict:
        """Métricas de consumo de una compañía (panel de plataforma)."""
        if not company_id:
            return {}
        return {
            'cotizaciones': self.contar_cotizaciones_company(company_id),
            'fast_quote_estimates_month': self.contar_estimaciones_fast_quote_mes(company_id),
            'pdfs': self._contar_pdfs_company(company_id),
            'usuarios': self._contar_usuarios_company(company_id),
        }

    def _contar_pdfs_company(self, company_id: str) -> int:
        """Cuenta PDFs almacenados de una compañía (service key, fallback PG)."""
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('pdf_storage').select('id').eq('company_id', company_id).execute()
                return len(resp.data or [])
        except Exception as e:
            print(f"[PLATFORM] SDK _contar_pdfs_company: {e}")
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT COUNT(*) FROM public.pdf_storage WHERE company_id = %s",
                    (company_id,)
                )
                count = cursor.fetchone()[0]
                cursor.close()
                return int(count)
        except Exception as e:
            print(f"[PLATFORM] Error _contar_pdfs_company: {e}")
        return 0

    def _contar_usuarios_company(self, company_id: str) -> int:
        """Cuenta usuarios (perfiles) activos de una compañía."""
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('profiles').select('id').eq('company_id', company_id).eq('is_active', True).execute()
                return len(resp.data or [])
        except Exception as e:
            print(f"[PLATFORM] SDK _contar_usuarios_company: {e}")
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT COUNT(*) FROM public.profiles WHERE company_id = %s AND is_active = true",
                    (company_id,)
                )
                count = cursor.fetchone()[0]
                cursor.close()
                return int(count)
        except Exception as e:
            print(f"[PLATFORM] Error _contar_usuarios_company: {e}")
        return 0

    # ================================================================
    # FAST QUOTE — PROMPT DE CRITERIOS (v3)
    # ================================================================

    def get_fast_quote_prompt(self, company_id: str) -> str:
        """Obtiene el prompt de criterios de la compañía. Devuelve string vacío si no hay."""
        # Intento 1: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT prompt_text
                       FROM public.fast_quote_prompt
                       WHERE company_id = %s""",
                    (company_id,)
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    return row[0] or ''
        except Exception as e:
            print(f"[FAST_QUOTE] Error PG get_fast_quote_prompt: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Intento 2: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('fast_quote_prompt') \
                    .select('prompt_text') \
                    .eq('company_id', company_id) \
                    .execute()
                if resp.data and len(resp.data) > 0:
                    return resp.data[0].get('prompt_text', '') or ''
        except Exception as e:
            print(f"[FAST_QUOTE] Error SDK get_fast_quote_prompt: {e}")

        return ''

    def save_fast_quote_prompt(self, company_id: str, prompt_text: str) -> bool:
        """Guarda o actualiza el prompt de criterios (UPSERT vía PostgreSQL directo)."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """INSERT INTO public.fast_quote_prompt (company_id, prompt_text)
                       VALUES (%s, %s)
                       ON CONFLICT (company_id)
                       DO UPDATE SET prompt_text = EXCLUDED.prompt_text,
                                     updated_at = NOW()
                       RETURNING prompt_text""",
                    (company_id, prompt_text)
                )
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                return row is not None
        except Exception as e:
            print(f"[FAST_QUOTE] Error save_fast_quote_prompt: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return False

    # ================================================================
    # FAST QUOTE — CRITERIOS GLOBALES (v11, singleton)
    # ================================================================

    def get_fast_quote_global_prompt(self) -> str:
        """Obtiene los criterios globales de Fast Quote (una sola fila, id=1)."""
        # Intento 1: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    "SELECT prompt_text FROM public.fast_quote_global_prompt WHERE id = 1"
                )
                row = cursor.fetchone()
                cursor.close()
                if row:
                    return row[0] or ''
        except Exception as e:
            print(f"[FAST_QUOTE] Error PG get_fast_quote_global_prompt: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Intento 2: SDK con service key
        try:
            from supabase import create_client
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                resp = client.table('fast_quote_global_prompt') \
                    .select('prompt_text') \
                    .eq('id', 1) \
                    .execute()
                if resp.data and len(resp.data) > 0:
                    return resp.data[0].get('prompt_text', '') or ''
        except Exception as e:
            print(f"[FAST_QUOTE] Error SDK get_fast_quote_global_prompt: {e}")

        return ''

    def save_fast_quote_global_prompt(self, prompt_text: str) -> bool:
        """Guarda o actualiza los criterios globales (upsert del singleton id=1)."""
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """INSERT INTO public.fast_quote_global_prompt (id, prompt_text)
                       VALUES (1, %s)
                       ON CONFLICT (id)
                       DO UPDATE SET prompt_text = EXCLUDED.prompt_text,
                                     updated_at = NOW()
                       RETURNING prompt_text""",
                    (prompt_text,)
                )
                row = cursor.fetchone()
                self.pg_connection.commit()
                cursor.close()
                return row is not None
        except Exception as e:
            print(f"[FAST_QUOTE] Error save_fast_quote_global_prompt: {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass
        return False

    # ================================================================
    # FAST QUOTE — CUOTA MENSUAL (para límites del plan)
    # ================================================================

    def registrar_estimacion_fast_quote(self, company_id: str) -> bool:
        """Registra una estimación de Fast Quote (para la cuota mensual)."""
        if not company_id:
            return False

        # Intento 1: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """INSERT INTO public.fast_quote_usage (company_id)
                       VALUES (%s)""",
                    (company_id,)
                )
                self.pg_connection.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[FAST_QUOTE] Error registrar uso (PG): {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Intento 2: SDK con service key
        try:
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                client.table('fast_quote_usage').insert({'company_id': company_id}).execute()
                return True
        except Exception as e:
            print(f"[FAST_QUOTE] Error registrar uso (SDK): {e}")

        return False

    def contar_estimaciones_fast_quote_mes(self, company_id: str) -> int:
        """Cuenta las estimaciones Fast Quote del mes calendario actual."""
        if not company_id:
            return 0

        # Intento 1: PostgreSQL directo (conteo exacto del mes)
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT COUNT(*) FROM public.fast_quote_usage
                       WHERE company_id = %s
                         AND created_at >= date_trunc('month', NOW())""",
                    (company_id,)
                )
                count = _row_scalar(cursor.fetchone())
                cursor.close()
                return int(count or 0)
        except Exception as e:
            print(f"[FAST_QUOTE] Error contando uso (PG): {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Intento 2: SDK con service key (mejor esfuerzo)
        try:
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                month_start = datetime.now(timezone.utc).replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0
                ).isoformat()
                resp = client.table('fast_quote_usage') \
                    .select('id') \
                    .eq('company_id', company_id) \
                    .gte('created_at', month_start) \
                    .execute()
                return len(resp.data or [])
        except Exception as e:
            print(f"[FAST_QUOTE] Error contando uso (SDK): {e}")

        return 0

    def registrar_pdf_simple(self, company_id: str) -> bool:
        """Registra una cotización simple creada (para la cuota mensual de PDFs)."""
        if not company_id:
            return False

        # Intento 1: PostgreSQL directo
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """INSERT INTO public.simple_pdf_usage (company_id)
                       VALUES (%s)""",
                    (company_id,)
                )
                self.pg_connection.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[PDF_SIMPLE] Error registrar uso (PG): {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Intento 2: SDK con service key
        try:
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                client.table('simple_pdf_usage').insert({'company_id': company_id}).execute()
                return True
        except Exception as e:
            print(f"[PDF_SIMPLE] Error registrar uso (SDK): {e}")

        return False

    def contar_pdfs_mes(self, company_id: str) -> int:
        """Cuenta las cotizaciones simples del mes calendario actual."""
        if not company_id:
            return 0

        # Intento 1: PostgreSQL directo (conteo exacto del mes)
        try:
            if self.pg_connection and not self.pg_connection.closed:
                try:
                    self.pg_connection.rollback()
                except:
                    pass
                cursor = self.pg_connection.cursor()
                cursor.execute(
                    """SELECT COUNT(*) FROM public.simple_pdf_usage
                       WHERE company_id = %s
                         AND created_at >= date_trunc('month', NOW())""",
                    (company_id,)
                )
                count = _row_scalar(cursor.fetchone())
                cursor.close()
                return int(count or 0)
        except Exception as e:
            print(f"[PDF_SIMPLE] Error contando uso (PG): {e}")
            try:
                self.pg_connection.rollback()
            except:
                pass

        # Intento 2: SDK con service key (mejor esfuerzo)
        try:
            url = os.getenv('SUPABASE_URL')
            key = os.getenv('SUPABASE_SERVICE_KEY')
            if url and key:
                client = create_client(url, key)
                month_start = datetime.now(timezone.utc).replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0
                ).isoformat()
                resp = client.table('simple_pdf_usage') \
                    .select('id') \
                    .eq('company_id', company_id) \
                    .gte('created_at', month_start) \
                    .execute()
                return len(resp.data or [])
        except Exception as e:
            print(f"[PDF_SIMPLE] Error contando uso (SDK): {e}")

        return 0

    def close(self):
        """Cierra conexiones del manager."""
        if self.pg_connection:
            try:
                self.pg_connection.close()
                print("[SUPABASE] Conexión PostgreSQL cerrada")
            except:
                pass

        # El cliente Supabase no necesita cierre explícito
        print("[SUPABASE] SupabaseManager cerrado")

    def cerrar_conexion(self):
        """Alias para close() - compatibilidad con código existente"""
        self.close()

# Alias para compatibilidad con código existente
DatabaseManager = SupabaseManager