"""ERP guard chain: role gates + tenant enablement + route matrix.

Server-side authorization decided here; the frontend only hides controls
(spec erp-write-foundation, ADR-0008-06):
- WF-1s1  JWT (via get_current_user, HTTPBearer) → 401 without a token.
- WF-1s2  annulments: admin/gerente only (parity with the legacy formuleo).
- WF-1s3  collections: admin/gerente (vendedor read-only there).
- WF-2s1  route matrix deny happens BEFORE business validation; the ERP
          entries live here until slice 2 mounts the routers, so the
          production-route audit in test_auth_modules stays untouched.
- WF-3s1  tenant gate: only tenants with erp.enabled=true reach the engine;
          masvital → 403 "no está habilitado".
- WF-3s2  the write scope (empresa) is resolved server-side from
          tenants.yaml — the client never supplies it.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal

from fastapi import Depends, HTTPException, status

from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.tenant_dep import get_tenant
from motoshop_api.auth.users import User
from motoshop_api.tenants import Tenant, TenantErpConfig

__all__ = [
    "CausacionUnbalanced",
    "ERP_ROUTE_MODULES",
    "ERP_WRITE_ROLES",
    "Hay_Cie_Eli",
    "PeriodLockedError",
    "TenantErpConfig",
    "assert_causacion_balanced",
    "assert_period_open",
    "hay_cie_eli",
    "require_erp_annul",
    "require_erp_bank_verification",
    "require_erp_collections_write",
    "require_erp_egresos_read",
    "require_erp_masters_write",
    "require_erp_tenant",
    "require_erp_tenant_any_node",
    "require_erp_write",
]


# ERP routes are policy-declared here from slice 1 so routers in slices 2+ inherit
# the matrix automatically via route_modules(). They are NOT part of
# module_access.ROUTE_MODULES: that dict mirrors routes mounted in the
# production app and an audit test enforces the exact 1:1 (adding unmounted
# entries there would break test_auth_modules until slice 2 ships them).
ERP_ROUTE_MODULES: dict[tuple[str, str], tuple[str, ...]] = {
    ("GET", "/api/erp/terceros"): ("erp-masters",),
    ("GET", "/api/erp/terceros/{id}"): ("erp-masters",),
    ("POST", "/api/erp/terceros"): ("erp-masters-write",),
    ("PATCH", "/api/erp/terceros/{id}"): ("erp-masters-write",),
    # User admin's seller picker; the route itself is admin-only.
    ("GET", "/api/erp/vendedores"): ("erp-masters",),
    ("GET", "/api/erp/productos"): ("erp-masters",),
    ("GET", "/api/erp/productos/{id}"): ("erp-masters",),
    ("POST", "/api/erp/productos"): ("erp-masters-write",),
    ("PATCH", "/api/erp/productos/{id}"): ("erp-masters-write",),
    ("GET", "/api/erp/marcas"): ("erp-masters",),
    ("GET", "/api/erp/bodegas"): ("erp-masters",),
    ("POST", "/api/erp/invoices"): ("erp-invoicing",),
    ("POST", "/api/pos/sales"): ("erp-invoicing",),
    # Cajeros que la caja puede elegir para la venta (quien vende los ve).
    ("GET", "/api/pos/cajeros"): ("erp-invoicing",),
    ("GET", "/api/pos/sales"): ("pos", "ventas-summary"),
    ("GET", "/api/pos/products"): ("erp-invoicing",),
    ("GET", "/api/pos/products/catalog"): ("erp-invoicing",),
    ("GET", "/api/pos/products/by-code"): ("erp-invoicing",),
    # Clientes desde la caja: quien vende los busca y los crea sin Maestros.
    ("GET", "/api/pos/customers"): ("erp-invoicing", "pos"),
    ("POST", "/api/pos/customers"): ("erp-invoicing",),
    # Ventas en espera de la caja; ver y traer las de otras cajas es sólo admin.
    ("PUT", "/api/pos/ventas-abiertas/mias"): ("erp-invoicing",),
    ("GET", "/api/pos/ventas-abiertas"): ("erp-invoicing",),
    ("POST", "/api/pos/ventas-abiertas/{venta_id}/traer"): ("erp-invoicing",),
    # Ventas cobradas sin confirmar; ver y enviar las de otras cajas es sólo admin.
    ("PUT", "/api/pos/ventas-pendientes/mias"): ("erp-invoicing",),
    ("GET", "/api/pos/ventas-pendientes"): ("erp-invoicing",),
    ("POST", "/api/pos/ventas-pendientes/estado"): ("erp-invoicing",),
    ("POST", "/api/pos/ventas-pendientes/{venta_id}/enviar"): ("erp-invoicing",),
    ("POST", "/api/pos/sales/{cod_clase}/{num_documento}/comprobante-foto"): ("erp-invoicing",),
    ("GET", "/api/pos/comprobantes-foto"): ("pos", "ventas-summary", "erp-cash"),
    ("GET", "/api/pos/sales/{cod_clase}/{num_documento}/comprobante-foto"): (
        "pos",
        "ventas-summary",
        "erp-cash",
    ),
    ("GET", "/api/erp/invoices/{numfven}/receipt"): ("erp-invoicing",),
    ("POST", "/api/erp/receipts"): ("erp-cash",),
    ("POST", "/api/erp/cash/movements"): ("erp-cash",),
    ("POST", "/api/erp/cash/egresos"): ("erp-cash",),
    # Consulta de comprobantes de egreso (Movimientos → Egresos); el rol lo
    # acota require_erp_egresos_read.
    ("GET", "/api/erp/cash/egresos"): ("erp-cash",),
    ("GET", "/api/erp/cash/egresos/resumen"): ("erp-cash",),
    ("POST", "/api/erp/cash/arqueo"): ("erp-cash",),
    ("POST", "/api/erp/bank/consignments"): ("erp-cash",),
    ("POST", "/api/erp/bank/verificaciones"): ("erp-cash",),
    ("GET", "/api/erp/bank/verificaciones/{job_id}"): ("erp-cash",),
    ("GET", "/api/erp/bank/candidates"): ("erp-cash",),
    ("GET", "/api/erp/bank/movements"): ("erp-cash",),
    ("GET", "/api/erp/bank/sync-status"): ("erp-cash",),
    ("GET", "/api/erp/bank/diagnostico"): ("erp-cash",),
    ("POST", "/api/erp/bank/pausa/liberar"): ("erp-cash",),
    ("GET", "/api/erp/bank/ventas-verificadas"): ("erp-cash",),
    ("POST", "/api/erp/bank/ventas/{cod_clase}/{num_documento}/verificacion"): ("erp-cash",),
    ("POST", "/api/erp/bank/reconciliation/{movimiento_id}/apply"): ("erp-cash",),
    ("POST", "/api/erp/documents/{codclas}/{numfven}/annulment"): ("erp-anulaciones",),
}

# Roles allowed to WRITE documents (WF-1s1): same population as the legacy
# permisosfac flow. Annulments/collections are admin+gerente only.
ERP_WRITE_ROLES = frozenset({"admin", "gerente", "vendedor"})
ERP_ERP_MANAGEMENT_ROLES = frozenset({"admin", "gerente"})


# ─── accounting causación balance (slice 3, task 3.4) ────────────


class CausacionUnbalanced(Exception):
    """The accounting causación does not balance — the save MUST abort.

    Spec SI-9s1/SI-9s2: ``Σ valdeb = Σ valcre`` over the ``detcuentas`` rows
    of one document. ``unmapped`` names the postings whose account mapping
    was missing (a bad account mapping is the usual cause: the counterpart
    entry could not be written).
    """

    def __init__(
        self,
        total_debit: Decimal,
        total_credit: Decimal,
        unmapped: Iterable[str] = (),
    ):
        self.total_debit = total_debit
        self.total_credit = total_credit
        self.unmapped = list(unmapped)
        detail = (
            f"la causación no cuadra: Σdeb={total_debit} ≠ Σcred={total_credit}"
        )
        if self.unmapped:
            detail += "; falta la cuenta de: " + ", ".join(self.unmapped)
        super().__init__(detail)


def assert_causacion_balanced(
    entries: Iterable[Mapping[str, object]],
    *,
    unmapped: Iterable[str] = (),
) -> None:
    """Guard: the document's accounting entries MUST balance (SI-9s1).

    ``entries`` are the ``detcuentas`` rows (``valdeb``/``valhab``). The
    check runs INSIDE the save unit so an unbalanced causación rolls the
    unit back, leaves zero legacy rows and marks the journal FAILED.
    """
    rows = list(entries)
    total_debit = sum((_as_decimal(row.get("valdeb")) for row in rows), Decimal("0"))
    total_credit = sum((_as_decimal(row.get("valhab")) for row in rows), Decimal("0"))
    missing = list(unmapped)
    if missing or total_debit != total_credit:
        raise CausacionUnbalanced(total_debit, total_credit, missing)


def _as_decimal(value: object) -> Decimal:
    """Legacy numeric (str/Decimal) → Decimal, exact."""
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


# ─── period lock (Hay_Cie_Eli — shared by cash docs and slice 5) ───


class PeriodLockedError(Exception):
    """409: the document date falls inside a closed accounting period.

    Shared contract: the cash write path (CC-6) and the annulment path
    (slice 5, AN-1s2) reject the SAME truth — the ``cierresper`` closure.
    Routers map ``detail()`` into ``HTTPException(409, detail=...)``.
    """

    def __init__(self, message: str, *, period: dict | None = None):
        super().__init__(message)
        self.message = message
        self.period = period or {}

    def detail(self) -> dict:
        return {
            "message": self.message,
            "code": "period_locked",
            "period": self.period,
        }


#: `cierresper.tipcie` values that close a period (P/M/A).
LOCKED_PERIOD_TYPES = frozenset({"P", "M", "A"})


def _as_date(value: object) -> date | None:
    """Legacy date column (DATE/datetime/ISO string) → ``date``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def hay_cie_eli(
    periods: Iterable[Mapping[str, object]],
    *,
    fecha: object,
    codclas: str = "",
    numnum: str = "",
) -> dict | None:
    """``Hay_Cie_Eli`` parity: is ``fecha`` inside a closed accounting period?

    ``periods`` are the ``cierresper`` rows (``fecdes``/``fechas``/``tipcie``
    plus the optional ``codclas``/``numaju`` scope). A closure with a blank
    ``codclas``/``numaju`` locks EVERY document of the period; a closure that
    names them locks only that document. Returns the offending row or ``None``.

    At CREATION time the document number is not reserved yet, so a closure
    scoped to a single ``numaju`` cannot be matched yet — the class/date rule
    is the one enforced (the annulment path, which works on an existing
    document, matches the number too).
    """
    target = _as_date(fecha)
    if target is None:
        return None
    for row in periods:
        tipcie = str(row.get("tipcie") or "").upper()
        if tipcie not in LOCKED_PERIOD_TYPES:
            continue
        row_class = str(row.get("codclas") or "").strip()
        row_number = str(row.get("numaju") or "").strip()
        if row_class and row_class != str(codclas or "").strip():
            continue
        if row_number and row_number != str(numnum or "").strip():
            continue
        start = _as_date(row.get("fecdes"))
        end = _as_date(row.get("fechas"))
        if start is None and end is None:
            continue
        if start is not None and target < start:
            continue
        if end is not None and target > end:
            continue
        return dict(row)
    return None


#: Legacy spelling kept as an alias so the traceability is explicit.
Hay_Cie_Eli = hay_cie_eli


def assert_period_open(
    periods: Iterable[Mapping[str, object]],
    *,
    fecha: object,
    codclas: str = "",
    numnum: str = "",
    what: str = "el documento",
) -> None:
    """Raise :class:`PeriodLockedError` when the date is inside a closure."""
    locked = hay_cie_eli(periods, fecha=fecha, codclas=codclas, numnum=numnum)
    if locked is None:
        return
    raise PeriodLockedError(
        f"La fecha de {what} está dentro de un período contable cerrado "
        f"({locked.get('fecdes')} - {locked.get('fechas')})",
        period=locked,
    )


# ─── role gates ────────────────────────────────────────────────


async def require_erp_write(user: User = Depends(get_current_user)) -> User:
    """Document-creating/routing roles (WF-1s1)."""
    if user.role not in ERP_WRITE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Rol '{user.role}' no tiene permiso de escritura",
        )
    return user


async def require_erp_masters_write(user: User = Depends(get_current_user)) -> User:
    """Masters write guard (MW-5): legacy parity reserves create/edit to
    admin/gerente — a matrix grant can never widen the role population."""
    if user.role not in ERP_ERP_MANAGEMENT_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Rol '{user.role}' no tiene permiso de escritura de maestros",
        )
    return user


async def require_erp_annul(user: User = Depends(get_current_user)) -> User:
    """Annulment guard (WF-1s2): legacy parity reserves this to admin/gerente."""
    if user.role not in ERP_ERP_MANAGEMENT_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Rol '{user.role}' no tiene permiso de anulación",
        )
    return user


async def require_erp_collections_write(
    user: User = Depends(get_current_user),
) -> User:
    """Collections/consignments guard (WF-1s3) — admin/gerente only."""
    if user.role not in ERP_ERP_MANAGEMENT_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Rol '{user.role}' no tiene permiso de escribir recaudos/cargos",
        )
    return user


async def require_erp_egresos_read(user: User = Depends(get_current_user)) -> User:
    """Consulta de comprobantes de egreso: sólo admin/gerente.

    Los cajeros también tienen ``erp-cash`` (verifican transferencias desde el
    POS), y los egresos traen pagos a la familia, nómina y proveedores. La
    matriz exige el módulo; este guard acota el rol.
    """
    if user.role not in ERP_ERP_MANAGEMENT_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Rol '{user.role}' no puede ver los comprobantes de egreso",
        )
    return user


async def require_erp_bank_verification(
    user: User = Depends(get_current_user),
) -> User:
    """Allow POS roles to request a bank check; ``erp-cash`` gates the route.

    This creates a read-only verification job, not a receipt or cash movement.
    Keep the role population aligned with POS invoice creation and leave the
    route-module matrix as the explicit permission check.
    """
    if user.role not in ERP_WRITE_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Rol '{user.role}' no tiene permiso para verificar pagos",
        )
    return user


# ─── tenant gate ───────────────────────────────────────────────


async def require_erp_tenant(tenant_id: str = Depends(get_tenant)) -> Tenant:
    """Only tenants with erp.enabled=true reach the engine (WF-3s1)."""
    tenant = await require_erp_tenant_any_node(tenant_id)
    exigir_nodo_del_tenant(tenant_id)
    return tenant


async def require_erp_tenant_any_node(tenant_id: str = Depends(get_tenant)) -> Tenant:
    """Same tenant gate, for data that is NOT in this node's MySQL.

    The other business' PC and Render can serve it when the business' own PC
    is down (e.g. the cloud copy of the pending POS sales).
    """
    config = _erp_configs().get(tenant_id)
    if config is None or not config.enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"El tenant '{tenant_id}' no está habilitado para escrituras "
            "transaccionales ERP",
        )
    return _tenant_model(tenant_id)


# ─── node ownership: a PC only serves the business whose MySQL it holds ──

#: Error code when this node holds another business' SgHermes database.
CODIGO_TENANT_NO_SERVIDO = "tenant_no_servido"


def tenant_del_nodo(
    base_del_nodo: str | None = None,
    configs: Mapping[str, TenantErpConfig] | None = None,
) -> str | None:
    """Business whose SgHermes lives in this process' MySQL, or ``None``.

    Each PC runs its own API against its own legacy database
    (``MYSQL_DATABASE``), and ``tenants.yaml`` names that database per
    business (``erp.database``). ``None`` means "cannot tell" (no database
    configured, or a name no business claims): the caller must then let the
    request through, so a naming mismatch never blocks a legitimate node.
    """
    if base_del_nodo is None:
        from motoshop_api.config import settings

        base_del_nodo = settings.mysql_database
    base = (base_del_nodo or "").strip().lower()
    if not base:
        return None
    configs = _erp_configs() if configs is None else configs
    duenos = [
        tenant_id
        for tenant_id, config in configs.items()
        if (config.database or "").strip().lower() == base
    ]
    return duenos[0] if len(duenos) == 1 else None


def _guarda_de_nodo_activa() -> bool:
    """The hermetic suite runs on fakes and Render holds no SgHermes."""
    from motoshop_api.config import settings

    return settings.env != "test" and not os.environ.get("RENDER")


def exigir_nodo_del_tenant(
    tenant_id: str,
    *,
    base_del_nodo: str | None = None,
    configs: Mapping[str, TenantErpConfig] | None = None,
    activa: bool | None = None,
) -> None:
    """503 ``tenant_no_servido`` when this PC holds ANOTHER business' data.

    The frontend proxy falls back to the other business' PC when a node blips
    (tunnel reconnects last ~30 s). ERP reads go to the node's MySQL, so that
    PC answered with its own invoices, products and prices under the other
    business' name: MasVital's POS listed MotoShop's (empty) sales on
    2026-12-12. Rejecting here makes the failover honest — the proxy keeps
    looking, and the cashier sees "that PC is not answering" instead of
    someone else's data.
    """
    if not (_guarda_de_nodo_activa() if activa is None else activa):
        return
    nodo = tenant_del_nodo(base_del_nodo, configs)
    if nodo is None or nodo == tenant_id:
        return
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": CODIGO_TENANT_NO_SERVIDO,
            "error_codigo": CODIGO_TENANT_NO_SERVIDO,
            "message": (
                f"Esta PC tiene la base de '{nodo}': los datos en vivo de "
                f"'{tenant_id}' solo se leen en la PC de '{tenant_id}', que no "
                "respondió. Reintenta en unos segundos."
            ),
            "retryable": True,
            "tenant_del_nodo": nodo,
        },
    )


async def require_tenant_node(tenant_id: str = Depends(get_tenant)) -> str:
    """Router-level dependency for ERP routes that skip ``require_erp_tenant``."""
    exigir_nodo_del_tenant(tenant_id)
    return tenant_id


def _erp_configs() -> dict[str, TenantErpConfig]:
    from motoshop_api.tenants import get_all_tenants

    return {tid: tenant.erp for tid, tenant in get_all_tenants().items()}


def _tenant_model(tenant_id: str) -> Tenant:
    from motoshop_api.tenants import get_tenant_config

    tenant = get_tenant_config(tenant_id)
    if tenant is None:  # get_tenant already validated existence; defensive
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant no encontrado")
    return tenant
