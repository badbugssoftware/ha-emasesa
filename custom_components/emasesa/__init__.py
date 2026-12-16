"""Integración EMASESA (Aguas de Sevilla) para Home Assistant."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .api import EmasesaClient, EmasesaError
from .calidad import EmasesaCalidadCoordinator
from .const import (
    CONF_CONTRACT_ID,
    CONF_DEVICE_ID,
    CONF_INCIDENT_RADIUS,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_PASSWORD,
    CONF_UBICACION_CONFIRMADA,
    CONF_USERNAME,
    DEFAULT_INCIDENT_RADIUS,
    DOMAIN,
    INITIAL_BACKFILL_DAYS,
    ISSUE_MARCAR_SUMINISTRO,
    OPCIONES_OBSOLETAS,
    PLATFORMS,
    REDES_SINAC,
)
from .coordinator import EmasesaCoordinator, coste_store
from .entity import LEGACY_RESERVOIR_DEVICE
from .redes import cargar_limites, red_de

_LOGGER = logging.getLogger(__name__)


@callback
def _limpiar_opciones_obsoletas(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Retira ajustes de versiones anteriores que ya no hacen nada.

    El intervalo de sondeo dejó de ser configurable. Dejar el valor guardado
    en la entrada sería peor que borrarlo: seguiría apareciendo en el volcado
    de diagnóstico como si significase algo.
    """
    options = {k: v for k, v in entry.options.items() if k not in OPCIONES_OBSOLETAS}
    if options == dict(entry.options):
        return
    _LOGGER.debug(
        "Retiradas opciones que ya no se usan: %s",
        sorted(set(entry.options) - set(options)),
    )
    hass.config_entries.async_update_entry(entry, options=options)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Configura una entrada (un contrato de EMASESA)."""
    _limpiar_opciones_obsoletas(hass, entry)
    client = EmasesaClient(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data[CONF_DEVICE_ID],
    )

    coordinator = EmasesaCoordinator(
        hass,
        client,
        entry.data[CONF_CONTRACT_ID],
        entry.options.get(CONF_INCIDENT_RADIUS, DEFAULT_INCIDENT_RADIUS),
        entry.options.get(CONF_LATITUDE),
        entry.options.get(CONF_LONGITUDE),
    )
    await coordinator.async_config_entry_first_refresh()
    coordinator.calidad = await _preparar_calidad(hass, entry)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if coordinator.calidad is not None:
        # En segundo plano y no con first_refresh: SINAC tarda ~30 s y el
        # arranque de Home Assistant no tiene por qué esperarle. Hasta que
        # responda, los sensores de calidad quedan como no disponibles.
        entry.async_create_background_task(
            hass, coordinator.calidad.async_refresh(), f"{DOMAIN}_calidad_inicial"
        )
    # Después de montar las plataformas, no antes: para entonces los sensores
    # de embalses ya se han reasignado al dispositivo del contrato.
    _retirar_dispositivo_de_embalses(hass, entry, coordinator)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _async_register_services(hass)
    return True


async def _preparar_calidad(
    hass: HomeAssistant, entry: ConfigEntry
) -> EmasesaCalidadCoordinator | None:
    """Coordinator de SINAC para la red que abastece al suministro.

    La red es la del municipio en el que está el suministro, y eso sólo se da
    por bueno cuando alguien lo ha marcado en el mapa. Mientras no, no hay
    calidad del agua y se pide desde Reparaciones: enseñar el análisis del
    municipio de Home Assistant, que puede no ser el del suministro, sería
    peor que no enseñar ninguno.
    """
    issue_id = f"{ISSUE_MARCAR_SUMINISTRO}_{entry.entry_id}"
    if entry.options.get(CONF_UBICACION_CONFIRMADA):
        limites = await hass.async_add_executor_job(cargar_limites)
        red = red_de(
            entry.options.get(CONF_LATITUDE),
            entry.options.get(CONF_LONGITUDE),
            limites,
        )
        if red in REDES_SINAC:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
            return EmasesaCalidadCoordinator(hass, red)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_MARCAR_SUMINISTRO,
        translation_placeholders={"contrato": entry.title},
        data={"entry_id": entry.entry_id},
    )
    return None


@callback
def _retirar_dispositivo_de_embalses(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EmasesaCoordinator
) -> None:
    """Borra el sub-dispositivo de embalses que existía hasta la 0.6.0.

    Sus sensores ahora cuelgan del dispositivo del contrato, así que se queda
    vacío. Sólo se borra si de verdad no le queda ninguna entidad: si algo
    fuese mal en la reasignación, es preferible dejar un dispositivo de más
    que llevarse por delante el histórico de alguien.
    """
    registro = dr.async_get(hass)
    identificador = (DOMAIN, f"{coordinator.contract_id}{LEGACY_RESERVOIR_DEVICE}")
    # `async_get_device` avisa desde Home Assistant 2026.9 y deja de funcionar en
    # la 2027.8: los identificadores ya no son únicos entre entradas. Su
    # sustituta busca dentro de la entrada —justo lo que queremos, porque el
    # sub-dispositivo era suyo—, pero no existe en versiones antiguas.
    if hasattr(registro, "async_get_device_by_identifier"):
        dispositivo = registro.async_get_device_by_identifier(
            identificador, entry.entry_id
        )
    else:  # pragma: no cover - Home Assistant sin la API nueva
        dispositivo = registro.async_get_device(identifiers={identificador})
    if dispositivo is None:
        return
    if er.async_entries_for_device(
        er.async_get(hass), dispositivo.id, include_disabled_entities=True
    ):
        return
    registro.async_remove_device(dispositivo.id)
    _LOGGER.debug(
        "Retirado el sub-dispositivo de embalses del contrato %s", entry.title
    )


SERVICE_SIMULAR = "simular_factura"
SERVICE_RECARGAR = "recargar_historico"

_SIMULAR_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("consumo"): vol.Coerce(float),
        vol.Optional("fecha_desde"): cv.date,
        vol.Optional("fecha_hasta"): cv.date,
    }
)
_RECARGAR_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Optional("dias", default=INITIAL_BACKFILL_DAYS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=365)
        ),
    }
)


def _get_coordinator(hass: HomeAssistant, entry_id: str) -> EmasesaCoordinator:
    """Coordinator de la entrada indicada, o error legible para el usuario."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    if coordinator is None:
        raise ServiceValidationError(
            f"No hay ninguna integración EMASESA cargada con id {entry_id}"
        )
    return coordinator


@callback
def _async_register_services(hass: HomeAssistant) -> None:
    """Registra los servicios del dominio una sola vez."""
    if hass.services.has_service(DOMAIN, SERVICE_SIMULAR):
        return

    async def _simular(call: ServiceCall) -> ServiceResponse:
        coordinator = _get_coordinator(hass, call.data["config_entry_id"])
        periodo = (coordinator.data or {}).get("periodo_facturacion", {})
        desde: date | str | None = call.data.get("fecha_desde") or periodo.get("desde")
        hasta: date | str | None = call.data.get("fecha_hasta") or dt_util.now().date()
        if not desde:
            raise ServiceValidationError(
                "No se conoce el inicio del periodo; indica 'fecha_desde'."
            )
        try:
            sim = await coordinator.client.simulate_invoice(
                coordinator.contract_id, call.data["consumo"], desde, hasta
            )
        except EmasesaError as err:
            raise HomeAssistantError(f"EMASESA no pudo simular: {err}") from err
        conceptos: list[dict[str, Any]] = [
            {
                "concepto": c.get("concepto"),
                "unidades": c.get("unidades"),
                "precio_unitario": c.get("precioUnitario"),
                "total_con_iva": c.get("totalConIVA"),
            }
            for c in (sim.get("conceptosFacturables") or [])
        ]
        return {
            "importe": sim.get("importe"),
            "consumo": sim.get("consumo"),
            "dias": sim.get("dias"),
            "conceptos": conceptos,
        }

    async def _recargar(call: ServiceCall) -> None:
        coordinator = _get_coordinator(hass, call.data["config_entry_id"])
        await coordinator.async_reload_history(call.data["dias"])

    hass.services.async_register(
        DOMAIN,
        SERVICE_SIMULAR,
        _simular,
        schema=_SIMULAR_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RECARGAR, _recargar, schema=_RECARGAR_SCHEMA
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Descarga la entrada."""
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id, None)
        return True
    return False


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Al borrar el contrato, limpia lo que quedaba suyo fuera de la entrada.

    El aviso de marcar el suministro ya no tiene sentido, y el último total del
    simulador guardado para el coste confundiría a una instalación nueva del
    mismo contrato.
    """
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_MARCAR_SUMINISTRO}_{entry.entry_id}")
    contrato = entry.data.get(CONF_CONTRACT_ID)
    if contrato is not None:
        await coste_store(hass, str(contrato)).async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Recarga cuando cambian las opciones (ubicación o radio)."""
    await hass.config_entries.async_reload(entry.entry_id)
