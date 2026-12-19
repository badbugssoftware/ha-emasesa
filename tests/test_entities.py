"""Tests de las entidades (sensor y binary_sensor).

Montan la integración de verdad con un coordinator que devuelve un payload
fijo, así que cubren el camino completo: `async_setup_entry` → plataformas →
descripciones → estado publicado.

El test que más importa aquí es `test_los_unique_id_no_cambian`: los
identificadores de las entidades son el contrato con las instalaciones que ya
existen. Si cambian, Home Assistant crea entidades nuevas y el usuario pierde
su histórico.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.emasesa.const import (
    CONF_CONTRACT_ID,
    CONF_CONTRACT_NUMBER,
    CONF_DEVICE_ID,
    CONF_INCIDENT_RADIUS,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_PASSWORD,
    CONF_UBICACION_CONFIRMADA,
    CONF_USERNAME,
    DOMAIN,
)
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)

from .conftest import CONTRACT_ID, PASSWORD, USERNAME


@pytest.fixture(autouse=True)
async def _home_assistant(recorder_mock: Any, enable_custom_integrations: Any) -> None:
    """`recorder_mock` primero: la integración lo declara como dependencia."""
    return


# --------------------------------------------------------------------------- #
# Payload de ejemplo
# --------------------------------------------------------------------------- #
DATOS: dict[str, Any] = {
    "contract_id": CONTRACT_ID,
    "statistic_id": f"{DOMAIN}:{CONTRACT_ID}_water",
    "coste_periodo_eur": 23.47,
    "precio_m3_eur": 2.6078,
    "consumo_periodo_m3": 9.0,
    "periodo_facturacion": {
        "desde": "2026-06-15",
        "proxima_factura": "2026-08-15",
        "consumo_medio_l_dia": 187.0,
        "valoracion": "EFICIENTE",
        "valoracion_texto": "Tu consumo es eficiente",
        "ultima_telelectura": "2026-07-31",
    },
    "factura": {
        "importe": 41.22,
        "numero": "F2026-000123",
        "fecha_emision": "2026-06-14",
        "estado_cobro": "COBRADA",
        "consumo_m3": 17.0,
        "dias": 61,
        "periodo_desde": "2026-04-14",
        "periodo_hasta": "2026-06-13",
        "pendiente_total": 0.0,
    },
    "embalses": {
        "fecha": "2026-08-01",
        "porc_llenado": 80.4,
        "vol_embalsado_hm3": 179.6,
        "capacidad_hm3": 223.4,
        "por_embalse": [
            {
                "nombre": "Aracena",
                "porc_llenado": 76.2,
                "vol_embalsado_hm3": 96.4,
                "capacidad_hm3": 126.5,
            },
            {
                "nombre": "La Minilla",
                "porc_llenado": 91.3,
                "vol_embalsado_hm3": 53.1,
                "capacidad_hm3": 58.2,
            },
        ],
    },
    "incidencias": {
        "radio_m": 1000,
        "total_ciudad": 12,
        "cercanas": [
            {
                "categoria": "Avería en la red",
                "distancia_m": 320,
                "direccion": "C/ EJEMPLO",
            }
        ],
    },
    "fuga": {
        "analizado": True,
        "detectada": False,
        "noches": 3,
        "min_l_h": 0,
        "desde": "2026-07-29",
    },
    "averia_estimacion": False,
    "incidencia_pendiente": False,
    "fecha": "2026-07-31",
    "consumo_hoy_l": 16,
    "consumo_diurno_l": 15,
    "consumo_nocturno_l": 1,
    "indice_l": 443601,
    "total_m3": 443.601,
    "meter": {
        "indice_m3": 443,
        "fecha_lectura": "2026-07-31",
        "fabricante": "Contazara",
        "modelo": "CZ2000",
        "numero_serie": "20345678",
        "nbiot": True,
    },
}


# Lo que devuelve el coordinator de SINAC (ver parse_sinac_detail).
CALIDAD: dict[str, Any] = {
    "red": "Sevilla",
    "parametros": {
        "045": {
            "nombre": "Cloro libre residual",
            "valor": 0.8,
            "unidad": "mg/L",
            "fecha": "2026-09-11",
        },
        "047": {
            "nombre": "Conductividad",
            "valor": 262.0,
            "unidad": "µS/cm a 20ºC",
            "fecha": "2026-09-11",
        },
        "051": {
            "nombre": "PH",
            "valor": 7.9,
            "unidad": "Unidades pH",
            "fecha": "2026-09-11",
        },
        "054": {"nombre": "Turbidez", "valor": 0.2, "unidad": "UNF", "fecha": None},
        "065": {
            "nombre": "Dureza Total (CaCO3)",
            "valor": 120.0,
            "unidad": "mg/L",
            "fecha": "2026-01-07",
        },
        "026": {"nombre": "Nitrato", "valor": 2.0, "unidad": "mg/L", "fecha": None},
    },
    "ultimo_control": {
        "fecha": "2026-09-11",
        "calificacion": "AGUA APTA PARA EL CONSUMO",
    },
}


# Puntos dentro de cada municipio (el centro del pueblo) y uno de fuera.
SEVILLA = (37.3891, -5.9845)
CAMAS = (37.402, -6.033)
TOMARES = (37.375, -6.045)  # pegado a Sevilla, pero lo abastece Aljarafesa


def marcado(punto: tuple[float, float]) -> dict[str, Any]:
    """Opciones de una entrada con el suministro marcado en el mapa."""
    return {
        CONF_LATITUDE: punto[0],
        CONF_LONGITUDE: punto[1],
        CONF_UBICACION_CONFIRMADA: True,
    }


async def setup_integration(
    hass: HomeAssistant,
    datos: dict[str, Any] | None = None,
    calidad: dict[str, Any] | Exception | None = None,
    opciones: dict[str, Any] | None = None,
) -> MockConfigEntry:
    """Monta la integración con coordinators que no tocan la red.

    `calidad` es lo que devuelve SINAC; si es una excepción, SINAC falla. Por
    defecto el suministro está marcado en el mapa, en Sevilla.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=CONTRACT_ID,
        title="EMASESA 0012345678",
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_DEVICE_ID: "dispositivo-1",
            CONF_CONTRACT_ID: CONTRACT_ID,
            CONF_CONTRACT_NUMBER: "0012345678",
        },
        options=marcado(SEVILLA) if opciones is None else opciones,
    )
    entry.add_to_hass(hass)

    calidad = CALIDAD if calidad is None else calidad
    with (
        patch(
            "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
            return_value=DATOS if datos is None else datos,
        ),
        patch(
            "custom_components.emasesa.calidad.EmasesaCalidadCoordinator._async_update_data",
            side_effect=calidad if isinstance(calidad, Exception) else None,
            return_value=calidad,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def registro_unique_id(hass: HomeAssistant, entity_id: str) -> str:
    entrada = er.async_get(hass).async_get(entity_id)
    return entrada.unique_id if entrada else ""


def estado(hass: HomeAssistant, dominio: str, key: str) -> Any:
    """Estado de una entidad buscándola por su `unique_id`.

    Los `entity_id` dependen del idioma de Home Assistant en el momento del
    alta (`sensor..._meter_index` en inglés, `..._indice_del_contador` en
    español); el `unique_id` no cambia nunca.
    """
    entity_id = er.async_get(hass).async_get_entity_id(
        dominio, DOMAIN, f"{CONTRACT_ID}_{key}"
    )
    assert entity_id, f"no se ha creado ninguna entidad con la clave {key}"
    return hass.states.get(entity_id)


# --------------------------------------------------------------------------- #
# Identidad de las entidades
# --------------------------------------------------------------------------- #
# Estos identificadores son PÚBLICOS: ya están en las instalaciones de quien
# tiene la integración. Cambiar uno equivale a borrarle su histórico, así que
# esta lista sólo puede crecer.
UNIQUE_IDS_PUBLICADOS = {
    f"{CONTRACT_ID}_indice",
    f"{CONTRACT_ID}_consumo_hoy",
    f"{CONTRACT_ID}_coste_periodo",
    f"{CONTRACT_ID}_precio_m3",
    f"{CONTRACT_ID}_ultima_factura",
    f"{CONTRACT_ID}_deuda_pendiente",
    f"{CONTRACT_ID}_consumo_medio",
    f"{CONTRACT_ID}_dias_proxima_factura",
    f"{CONTRACT_ID}_embalses",
    f"{CONTRACT_ID}_embalse_aracena",
    f"{CONTRACT_ID}_embalse_la_minilla",
    f"{CONTRACT_ID}_posible_fuga",
    f"{CONTRACT_ID}_averia_contador",
    f"{CONTRACT_ID}_incidencia_pendiente",
    f"{CONTRACT_ID}_incidencia_cercana",
    f"{CONTRACT_ID}_calidad_cloro_libre",
    f"{CONTRACT_ID}_calidad_dureza",
    f"{CONTRACT_ID}_calidad_ph",
    f"{CONTRACT_ID}_calidad_conductividad",
    f"{CONTRACT_ID}_calidad_turbidez",
    f"{CONTRACT_ID}_calidad_nitrato",
    f"{CONTRACT_ID}_calidad_sodio",
    f"{CONTRACT_ID}_calidad_cloruro",
    f"{CONTRACT_ID}_calidad_sulfato",
    f"{CONTRACT_ID}_calidad_trihalometanos",
    f"{CONTRACT_ID}_calidad_agua",
}


async def test_los_unique_id_no_cambian(hass: HomeAssistant) -> None:
    """Blindaje contra refactores: los ids de entidad son un contrato."""
    entry = await setup_integration(hass)
    registro = er.async_get(hass)
    entidades = er.async_entries_for_config_entry(registro, entry.entry_id)

    assert {e.unique_id for e in entidades} == UNIQUE_IDS_PUBLICADOS


async def test_se_crean_todas_las_entidades(hass: HomeAssistant) -> None:
    entry = await setup_integration(hass)
    registro = er.async_get(hass)
    entidades = er.async_entries_for_config_entry(registro, entry.entry_id)

    assert sum(e.domain == "sensor" for e in entidades) == 21
    assert sum(e.domain == "binary_sensor" for e in entidades) == 5


# --------------------------------------------------------------------------- #
# Valores publicados
# --------------------------------------------------------------------------- #
async def test_sensores_principales(hass: HomeAssistant) -> None:
    await setup_integration(hass)

    indice = estado(hass, "sensor", "indice")
    assert indice is not None
    assert indice.state == "443.601"
    assert indice.attributes["indice_litros"] == 443601
    assert indice.attributes["numero_serie"] == "20345678"
    assert indice.attributes["telelectura_nbiot"] is True
    # El id de la estadística de largo plazo, para el panel de Energía.
    assert indice.attributes["estadistica_historica"] == f"{DOMAIN}:{CONTRACT_ID}_water"
    assert indice.attributes["unit_of_measurement"] == "m³"
    assert indice.attributes["state_class"] == "total_increasing"

    hoy = estado(hass, "sensor", "consumo_hoy")
    assert hoy.state == "16"
    assert hoy.attributes["consumo_nocturno_litros"] == 1
    # Es un valor diario: sin state_class, para que el recorder no lo sume.
    assert "state_class" not in hoy.attributes

    assert estado(hass, "sensor", "coste_periodo").state == ("23.47")
    assert estado(hass, "sensor", "precio_m3").state == ("2.6078")
    assert estado(hass, "sensor", "ultima_factura").state == "41.22"
    assert estado(hass, "sensor", "deuda_pendiente").state == "0.0"
    assert estado(hass, "sensor", "consumo_medio").state == ("187.0")


async def test_ultima_factura_lleva_los_datos_del_recibo(
    hass: HomeAssistant,
) -> None:
    await setup_integration(hass)
    factura = estado(hass, "sensor", "ultima_factura")

    assert factura.attributes["numero"] == "F2026-000123"
    assert factura.attributes["consumo_m3"] == 17.0
    assert factura.attributes["dias_facturados"] == 61
    assert factura.attributes["periodo_hasta"] == "2026-06-13"


@pytest.mark.freeze_time("2026-08-05 10:00:00+02:00")
async def test_dias_hasta_la_proxima_factura(hass: HomeAssistant) -> None:
    """Del 5 al 15 de agosto van 10 días."""
    await setup_integration(hass)
    assert estado(hass, "sensor", "dias_proxima_factura").state == "10"


@pytest.mark.freeze_time("2026-09-01 10:00:00+02:00")
async def test_la_proxima_factura_no_va_hacia_atras(hass: HomeAssistant) -> None:
    """Si la fecha ya pasó se muestra 0, no un número negativo."""
    await setup_integration(hass)
    assert estado(hass, "sensor", "dias_proxima_factura").state == "0"


async def test_fecha_de_factura_ilegible(hass: HomeAssistant) -> None:
    """Una fecha con formato inesperado deja el sensor en desconocido."""
    datos = {**DATOS, "periodo_facturacion": {"proxima_factura": "pronto"}}
    await setup_integration(hass, datos)
    assert estado(hass, "sensor", "dias_proxima_factura").state == (STATE_UNKNOWN)


# --------------------------------------------------------------------------- #
# Embalses
# --------------------------------------------------------------------------- #
async def _habilitar_embalses(
    hass: HomeAssistant, entry: MockConfigEntry, datos: dict[str, Any] | None = None
) -> None:
    """Activa los sensores por embalse, que vienen desactivados de fábrica."""
    registro = er.async_get(hass)
    for e in er.async_entries_for_config_entry(registro, entry.entry_id):
        if "_embalse_" in e.unique_id:
            registro.async_update_entity(e.entity_id, disabled_by=None)

    with patch(
        "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
        return_value=DATOS if datos is None else datos,
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


async def test_el_sensor_conjunto_lleva_el_desglose_en_atributos(
    hass: HomeAssistant,
) -> None:
    """Para ver a qué embalses se refiere sin activar seis sensores más."""
    await setup_integration(hass)

    conjunto = estado(hass, "sensor", "embalses")
    assert conjunto.state == "80.4"
    assert conjunto.attributes["capacidad_hm3"] == 223.4
    assert conjunto.attributes["volumen_hm3"] == 179.6
    assert conjunto.attributes["fecha"] == "2026-08-01"

    desglose = conjunto.attributes["por_embalse"]
    assert [e["nombre"] for e in desglose] == ["Aracena", "La Minilla"]
    assert desglose[0]["porc_llenado"] == 76.2


async def test_los_sensores_por_embalse_vienen_desactivados(
    hass: HomeAssistant,
) -> None:
    """Seis sensores más para un dato que ya está en los atributos estorban.

    Se crean igual, para que quien quiera histórico de un embalse concreto
    sólo tenga que activarlo.
    """
    entry = await setup_integration(hass)
    registro = er.async_get(hass)

    por_embalse = [
        e
        for e in er.async_entries_for_config_entry(registro, entry.entry_id)
        if "_embalse_" in e.unique_id
    ]
    assert len(por_embalse) == 2
    assert all(
        e.disabled_by is er.RegistryEntryDisabler.INTEGRATION for e in por_embalse
    )
    # Y por tanto no publican estado mientras no se activen.
    assert hass.states.get(por_embalse[0].entity_id) is None

    # El sensor conjunto, en cambio, sí está activo desde el principio.
    assert estado(hass, "sensor", "embalses").state == "80.4"


async def test_al_activarlos_publican_su_nivel(hass: HomeAssistant) -> None:
    entry = await setup_integration(hass)
    await _habilitar_embalses(hass, entry)

    aracena = estado(hass, "sensor", "embalse_aracena")
    assert aracena.state == "76.2"
    assert aracena.attributes["embalse"] == "Aracena"
    assert aracena.attributes["volumen_hm3"] == 96.4
    assert aracena.attributes["fecha"] == "2026-08-01"

    assert estado(hass, "sensor", "embalse_la_minilla").state == "91.3"


async def test_no_hay_subdispositivo_de_embalses(hass: HomeAssistant) -> None:
    """Todo cuelga del dispositivo del contrato: un cacharro, no dos.

    Hasta la 0.6.0 los embalses colgaban de un sub-dispositivo propio. Separaba
    bien lo de la ciudad de lo del usuario, pero a cambio metía un dispositivo
    de más en la lista para seis sensores que casi nadie mira.
    """
    entry = await setup_integration(hass)
    registro = dr.async_get(hass)

    contrato = registro.async_get_device_by_identifier(
        (DOMAIN, CONTRACT_ID), entry.entry_id
    )
    assert contrato is not None
    assert (
        registro.async_get_device_by_identifier(
            (DOMAIN, f"{CONTRACT_ID}_embalses"), entry.entry_id
        )
        is None
    )

    # Los sensores de embalses son del dispositivo del contrato.
    entidad = er.async_get(hass).async_get(
        er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{CONTRACT_ID}_embalses"
        )
    )
    assert entidad.device_id == contrato.id

    # Y ese dispositivo lleva los datos reales del contador.
    assert contrato.manufacturer == "Contazara"
    assert contrato.model == "CZ2000"
    assert contrato.serial_number == "20345678"


async def test_se_retira_el_subdispositivo_de_versiones_anteriores(
    hass: HomeAssistant,
) -> None:
    """Quien venga de la 0.5.1 tiene el dispositivo vacío: hay que quitarlo."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=CONTRACT_ID,
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_DEVICE_ID: "dispositivo-1",
            CONF_CONTRACT_ID: CONTRACT_ID,
            CONF_CONTRACT_NUMBER: "0012345678",
        },
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{CONTRACT_ID}_embalses")},
        name="Embalses EMASESA 0012345678",
    )

    with patch(
        "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
        return_value=DATOS,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert (
        dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, f"{CONTRACT_ID}_embalses"), entry.entry_id
        )
        is None
    )


async def test_no_se_retira_el_subdispositivo_si_le_quedan_entidades(
    hass: HomeAssistant,
) -> None:
    """Ante la duda, un dispositivo de más antes que borrarle el histórico."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=CONTRACT_ID,
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_DEVICE_ID: "dispositivo-1",
            CONF_CONTRACT_ID: CONTRACT_ID,
            CONF_CONTRACT_NUMBER: "0012345678",
        },
    )
    entry.add_to_hass(hass)
    viejo = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{CONTRACT_ID}_embalses")},
        name="Embalses EMASESA 0012345678",
    )
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{CONTRACT_ID}_algo_que_no_migro",
        config_entry=entry,
        device_id=viejo.id,
    )

    with patch(
        "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
        return_value=DATOS,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert (
        dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, f"{CONTRACT_ID}_embalses"), entry.entry_id
        )
        is not None
    )


async def test_sin_embalses_no_se_crean_sensores_individuales(
    hass: HomeAssistant,
) -> None:
    """La lista la decide la API: si no la manda, no hay sensores por embalse."""
    datos = {**DATOS, "embalses": {}}
    entry = await setup_integration(hass, datos)

    registro = er.async_get(hass)
    ids = {
        e.unique_id for e in er.async_entries_for_config_entry(registro, entry.entry_id)
    }
    assert not [i for i in ids if "_embalse_" in i]
    # El sensor conjunto sí existe, aunque esté en desconocido.
    assert f"{CONTRACT_ID}_embalses" in ids


async def test_embalse_que_desaparece_queda_no_disponible(
    hass: HomeAssistant,
) -> None:
    """Si la API deja de mandar un embalse, su sensor no inventa un valor."""
    entry = await setup_integration(hass)
    await _habilitar_embalses(hass, entry)
    assert estado(hass, "sensor", "embalse_aracena").state == "76.2"

    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.async_set_updated_data(
        {**DATOS, "embalses": {**DATOS["embalses"], "por_embalse": []}}
    )
    await hass.async_block_till_done()

    assert estado(hass, "sensor", "embalse_aracena").state == ("unavailable")


# --------------------------------------------------------------------------- #
# Sensores binarios
# --------------------------------------------------------------------------- #
async def test_binarios(hass: HomeAssistant) -> None:
    await setup_integration(hass)

    fuga = estado(hass, "binary_sensor", "posible_fuga")
    assert fuga.state == STATE_OFF
    assert fuga.attributes["noches_analizadas"] == 3

    assert estado(hass, "binary_sensor", "averia_contador").state == (STATE_OFF)
    assert estado(hass, "binary_sensor", "incidencia_pendiente").state == STATE_OFF

    cercana = estado(hass, "binary_sensor", "incidencia_cercana")
    assert cercana.state == STATE_ON
    assert cercana.attributes["numero"] == 1
    assert cercana.attributes["distancia_m"] == 320
    assert cercana.attributes["total_ciudad"] == 12


async def test_fuga_sin_analizar_queda_en_desconocido(hass: HomeAssistant) -> None:
    """Sin telelectura horaria no se puede afirmar que NO hay fuga.

    Decir "sin fuga" sin haber mirado ninguna noche es afirmar algo que no se
    sabe, y ese sensor es el que la gente usa para automatizar avisos.
    """
    datos = {**DATOS, "fuga": {"analizado": False, "noches": 0}}
    await setup_integration(hass, datos)

    fuga = estado(hass, "binary_sensor", "posible_fuga")
    assert fuga.state == STATE_UNKNOWN
    assert fuga.attributes["analizado"] is False


async def test_fuga_detectada(hass: HomeAssistant) -> None:
    datos = {
        **DATOS,
        "fuga": {
            "analizado": True,
            "detectada": True,
            "noches": 3,
            "min_l_h": 2,
            "desde": "2026-07-29",
        },
    }
    await setup_integration(hass, datos)

    fuga = estado(hass, "binary_sensor", "posible_fuga")
    assert fuga.state == STATE_ON
    assert fuga.attributes["consumo_minimo_nocturno_l"] == 2


async def test_averia_del_contador(hass: HomeAssistant) -> None:
    datos = {**DATOS, "averia_estimacion": True, "incidencia_pendiente": True}
    await setup_integration(hass, datos)

    assert estado(hass, "binary_sensor", "averia_contador").state == (STATE_ON)
    assert estado(hass, "binary_sensor", "incidencia_pendiente").state == STATE_ON


# --------------------------------------------------------------------------- #
# Datos incompletos
# --------------------------------------------------------------------------- #
async def test_payload_vacio_no_rompe_ninguna_entidad(hass: HomeAssistant) -> None:
    """Con un contrato sin telelectura casi todo llega vacío.

    Ninguna entidad puede petar por eso: como mucho quedan en "desconocido".
    """
    await setup_integration(hass, {"contract_id": CONTRACT_ID}, calidad={})

    for state in hass.states.async_all():
        if "calidad" in registro_unique_id(hass, state.entity_id):
            # Sin parámetros en SINAC no hay dato que mostrar: no disponible,
            # o desconocido el binario, que no depende de ningún parámetro.
            assert state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN), state.entity_id
        else:
            assert state.state in (STATE_UNKNOWN, STATE_OFF), state.entity_id


async def test_descarga_de_la_entrada(hass: HomeAssistant) -> None:
    entry = await setup_integration(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.entry_id not in hass.data.get(DOMAIN, {})


# --------------------------------------------------------------------------- #
# Diagnóstico
# --------------------------------------------------------------------------- #
async def test_el_diagnostico_no_lleva_datos_personales(hass: HomeAssistant) -> None:
    """El volcado de diagnóstico es lo que se adjunta a una incidencia pública.

    Hasta la 0.7.3 se colaban el número de contrato (en el título de la
    entrada, en sus datos y en los identificadores de las estadísticas), las
    coordenadas de la casa (en las opciones) y el número de serie del contador.
    """
    import json

    from custom_components.emasesa.const import (
        CONF_INCIDENT_RADIUS,
        CONF_LATITUDE,
        CONF_LONGITUDE,
        CONF_SUPPLY_ADDRESS,
    )
    from custom_components.emasesa.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=CONTRACT_ID,
        title="EMASESA 0012345678",
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_DEVICE_ID: "dispositivo-1",
            CONF_CONTRACT_ID: CONTRACT_ID,
            CONF_CONTRACT_NUMBER: "0012345678",
            CONF_SUPPLY_ADDRESS: "C/ EJEMPLO 1 ES:1 PL:03 PT:B",
        },
        options={
            CONF_LATITUDE: 37.3891,
            CONF_LONGITUDE: -5.9845,
            CONF_UBICACION_CONFIRMADA: True,
            CONF_INCIDENT_RADIUS: 1500,
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
            return_value=DATOS,
        ),
        patch(
            "custom_components.emasesa.calidad.EmasesaCalidadCoordinator._async_update_data",
            return_value=CALIDAD,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    volcado = json.dumps(await async_get_config_entry_diagnostics(hass, entry))

    for dato in (
        "0012345678",  # número de contrato
        CONTRACT_ID,  # id interno del contrato
        USERNAME,
        PASSWORD,
        "dispositivo-1",
        "C/ EJEMPLO",  # dirección del suministro
        "37.3891",  # coordenadas de la casa
        "-5.9845",
        "20345678",  # número de serie del contador
    ):
        assert dato not in volcado, f"el diagnóstico filtra {dato!r}"

    # Y sigue sirviendo para diagnosticar.
    assert '"incident_radius_m": 1500' in volcado
    assert '"red": "Sevilla"' in volcado
    assert '"total_m3": 443.601' in volcado
    assert "_water" in volcado


# --------------------------------------------------------------------------- #
# Calidad del agua (SINAC)
# --------------------------------------------------------------------------- #
async def test_sensores_de_calidad(hass: HomeAssistant) -> None:
    await setup_integration(hass)

    cloro = estado(hass, "sensor", "calidad_cloro_libre")
    assert cloro.state == "0.8"
    assert cloro.attributes["unit_of_measurement"] == "mg/L"
    assert cloro.attributes["fecha_analisis"] == "2026-09-11"
    assert cloro.attributes["red"] == "Sevilla"
    assert cloro.attributes["codigo_sinac"] == "045"
    assert cloro.attributes["state_class"] == "measurement"

    ph = estado(hass, "sensor", "calidad_ph")
    assert ph.state == "7.9"
    assert ph.attributes["device_class"] == "ph"

    conductividad = estado(hass, "sensor", "calidad_conductividad")
    assert conductividad.state == "262.0"
    assert conductividad.attributes["device_class"] == "conductivity"
    assert conductividad.attributes["unit_of_measurement"] == "μS/cm"

    assert estado(hass, "sensor", "calidad_dureza").state == "120.0"
    assert estado(hass, "sensor", "calidad_turbidez").state == "0.2"


async def test_los_parametros_secundarios_vienen_desactivados(
    hass: HomeAssistant,
) -> None:
    entry = await setup_integration(hass)
    registro = er.async_get(hass)
    desactivadas = {
        e.unique_id
        for e in er.async_entries_for_config_entry(registro, entry.entry_id)
        if e.disabled_by is not None
    }

    for key in ("nitrato", "sodio", "cloruro", "sulfato", "trihalometanos"):
        assert f"{CONTRACT_ID}_calidad_{key}" in desactivadas
    for key in ("cloro_libre", "dureza", "ph", "conductividad", "turbidez"):
        assert f"{CONTRACT_ID}_calidad_{key}" not in desactivadas


async def test_parametro_sin_notificar_queda_no_disponible(
    hass: HomeAssistant,
) -> None:
    calidad = {**CALIDAD, "parametros": {}}
    await setup_integration(hass, calidad=calidad)

    assert estado(hass, "sensor", "calidad_cloro_libre").state == STATE_UNAVAILABLE


async def test_agua_apta(hass: HomeAssistant) -> None:
    await setup_integration(hass)

    agua = estado(hass, "binary_sensor", "calidad_agua")
    assert agua.state == STATE_OFF
    assert agua.attributes["calificacion"] == "AGUA APTA PARA EL CONSUMO"
    assert agua.attributes["fecha_analisis"] == "2026-09-11"


async def test_agua_no_apta_es_un_problema(hass: HomeAssistant) -> None:
    calidad = {
        **CALIDAD,
        "ultimo_control": {
            "fecha": "2026-09-12",
            "calificacion": "AGUA NO APTA PARA EL CONSUMO",
        },
    }
    await setup_integration(hass, calidad=calidad)

    assert estado(hass, "binary_sensor", "calidad_agua").state == STATE_ON


async def test_sinac_caido_no_afecta_al_contrato(hass: HomeAssistant) -> None:
    """SINAC es otra fuente: si falla, el contador sigue como si nada."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    await setup_integration(hass, calidad=UpdateFailed("SINAC no respondió"))

    assert estado(hass, "sensor", "indice").state == "443.601"
    assert estado(hass, "sensor", "calidad_cloro_libre").state == STATE_UNAVAILABLE
    assert estado(hass, "binary_sensor", "calidad_agua").state == STATE_UNAVAILABLE


async def test_la_red_es_la_del_municipio_marcado_en_el_mapa(
    hass: HomeAssistant,
) -> None:
    entry = await setup_integration(hass)

    assert hass.data[DOMAIN][entry.entry_id].calidad.nombre_red == "Sevilla"
    assert hass.data[DOMAIN][entry.entry_id].calidad.id_red == "1374"
    assert not ir.async_get(hass).issues


async def test_el_punto_marcado_manda_sobre_la_ubicacion_de_home_assistant(
    hass: HomeAssistant,
) -> None:
    """Home Assistant en Sevilla y el suministro en Camas: análisis de Camas."""
    hass.config.latitude, hass.config.longitude = SEVILLA
    entry = await setup_integration(hass, opciones=marcado(CAMAS))

    assert hass.data[DOMAIN][entry.entry_id].calidad.nombre_red == "Camas"
    assert estado(hass, "sensor", "calidad_cloro_libre").state == "0.8"


async def test_sin_marcar_el_suministro_no_hay_calidad_y_se_pide(
    hass: HomeAssistant,
) -> None:
    """A quien ya tenía la integración se le pide el punto, a todos.

    Aunque Home Assistant esté en Sevilla no se da por hecho que el suministro
    también: enseñar el análisis de otro municipio sería peor que no enseñar
    ninguno. Tampoco vale la red elegida en la lista de la 0.8.0, que dejaba
    marcada Alcalá de Guadaíra sin querer; esa opción se retira.
    """
    hass.config.latitude, hass.config.longitude = SEVILLA
    entry = await setup_integration(hass, opciones={"red_sinac": "41004"})

    unique_ids = {
        e.unique_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    assert not any("calidad" in u for u in unique_ids)
    assert hass.data[DOMAIN][entry.entry_id].calidad is None
    assert "red_sinac" not in entry.options
    # El resto de la integración funciona igual.
    assert estado(hass, "sensor", "indice").state == "443.601"

    aviso = ir.async_get(hass).async_get_issue(
        DOMAIN, f"marcar_suministro_{entry.entry_id}"
    )
    assert aviso is not None
    assert aviso.is_fixable
    assert aviso.data == {"entry_id": entry.entry_id}


async def test_la_reparacion_marca_el_suministro_y_activa_la_calidad(
    hass: HomeAssistant, hass_client
) -> None:
    """Por la API de Reparaciones, igual que al pulsar el aviso en la interfaz.

    Home Assistant abre el flujo con {"issue_id": ...} como primera entrada:
    llamar al paso a mano, sin argumentos, no detecta si se confunde con el
    punto marcado.
    """
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "repairs", {})
    hass.config.latitude, hass.config.longitude = SEVILLA
    entry = await setup_integration(hass, opciones={CONF_INCIDENT_RADIUS: 1500})
    issue_id = f"marcar_suministro_{entry.entry_id}"
    client = await hass_client()

    resp = await client.post(
        "/api/repairs/issues/fix", json={"handler": DOMAIN, "issue_id": issue_id}
    )
    assert resp.status == 200
    result = await resp.json()
    assert result["type"] == "form"
    assert result["step_id"] == "ubicacion"
    # El mapa llega con la ubicación de Home Assistant ya puesta.
    campo = result["data_schema"][0]
    assert campo["name"] == "ubicacion"
    assert campo["default"] == {"latitude": SEVILLA[0], "longitude": SEVILLA[1]}
    flujo = f"/api/repairs/issues/fix/{result['flow_id']}"

    # Un punto fuera de EMASESA no vale: se avisa y se deja corregir.
    resp = await client.post(
        flujo, json={"ubicacion": {"latitude": TOMARES[0], "longitude": TOMARES[1]}}
    )
    result = await resp.json()
    assert result["type"] == "form"
    assert result["errors"] == {"base": "fuera_de_emasesa"}

    with (
        patch(
            "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
            return_value=DATOS,
        ),
        patch(
            "custom_components.emasesa.calidad.EmasesaCalidadCoordinator._async_update_data",
            return_value=CALIDAD,
        ),
    ):
        resp = await client.post(
            flujo, json={"ubicacion": {"latitude": CAMAS[0], "longitude": CAMAS[1]}}
        )
        assert resp.status == 200
        result = await resp.json()
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    # El «problema arreglado» dice a qué municipio se ha asignado.
    assert result["description_placeholders"] == {"municipio": "Camas"}
    # Se añade a las opciones que hubiera, sin pisarlas.
    assert entry.options == {CONF_INCIDENT_RADIUS: 1500, **marcado(CAMAS)}
    # La recarga (listener de opciones) crea ya las entidades de calidad.
    assert hass.data[DOMAIN][entry.entry_id].calidad.nombre_red == "Camas"
    assert estado(hass, "sensor", "calidad_cloro_libre").state == "0.8"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_marcar_el_suministro_en_configurar_tambien_vale(
    hass: HomeAssistant,
) -> None:
    entry = await setup_integration(hass, opciones={})
    issue_id = f"marcar_suministro_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with (
        patch(
            "custom_components.emasesa.coordinator.EmasesaCoordinator._async_update_data",
            return_value=DATOS,
        ),
        patch(
            "custom_components.emasesa.calidad.EmasesaCalidadCoordinator._async_update_data",
            return_value=CALIDAD,
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "ubicacion": {"latitude": CAMAS[0], "longitude": CAMAS[1]},
                CONF_INCIDENT_RADIUS: 1000,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == "create_entry"
    assert hass.data[DOMAIN][entry.entry_id].calidad.nombre_red == "Camas"
    assert estado(hass, "sensor", "calidad_cloro_libre").state == "0.8"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_al_borrar_el_contrato_se_borra_su_referencia_de_coste(
    hass: HomeAssistant,
) -> None:
    """El último total del simulador guardado no puede sobrevivir al contrato.

    Si se quedase, una instalación nueva del mismo contrato lo tomaría por
    suyo y apuntaría la diferencia con un total de hace meses.
    """
    from custom_components.emasesa.coordinator import coste_store

    entry = await setup_integration(hass)
    await coste_store(hass, CONTRACT_ID).async_save(
        {"coste": 10.0, "desde": "2026-07-01", "arrastre": 0.0}
    )

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert await coste_store(hass, CONTRACT_ID).async_load() is None
