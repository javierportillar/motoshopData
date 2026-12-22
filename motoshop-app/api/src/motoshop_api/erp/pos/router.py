"""POS sale adapter: the web POS screen -> the transactional ERP engine.

The POS screen (``frontfambus/app/(authenticated)/pos``) posts its own
payload to ``POST /api/pos/sales``. That endpoint did not exist on the
backend, so every sale was silently queued as "offline" and never reached
the legacy ledger.

This module is the bridge: it maps the POS payload onto the SAME contract
the POS screen already uses (legacy field names: ``candet``, ``valuni``,
``dctpes``, ``ivapes``, ``ipopes``) and delegates to the invoicing engine,
so the sale lands in ``sgHermes`` exactly like the desktop does:

    facventas (header) + detfventas (lines) + detapago (payments)
    + contadores (numbering, LOCK TABLES) + app_doc_journal (write-ahead)

The analytics side needs no change: the ETL reads the legacy tables, so
the dashboards pick the sale up on the next run.

Payment mapping (legacy ``formapago``):

    EFECTIVO     -> F01   (caja, tippag=1)
    DATAFONO     -> F03   (tarjeta debito, tippag=2)
    TRANSFERENCIA-> the tenant's `CONSIGNACION BANCO` form (resolved by label)
    CREDITO      -> F10   (cuentas x cobrar, tippag=4)
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal

import sqlalchemy.exc
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam

from motoshop_api.app_writes.repo import get_audit_repo
from motoshop_api.auth.deps import get_current_user
from motoshop_api.auth.users import User, cashier_label, get_all_users, get_user_by_username
from motoshop_api.erp.engine import ErpSaveFailed
from motoshop_api.erp.guards import PeriodLockedError, require_erp_tenant, require_erp_write
from motoshop_api.erp.invoicing.repo import (
    INVOICE_CODCON,
    LEGACY_CASH_REGISTER,
    FakeInvoicesRepo,
    RealInvoicesRepo,
    get_invoices_repo,
    seller_name,
)
from motoshop_api.erp.invoicing.schemas import (
    InvoiceCreate,
    InvoiceLineIn,
    InvoicePaymentIn,
)
from motoshop_api.erp.masters.repo import get_terceros_repo
from motoshop_api.erp.masters.validators import (
    InactiveMasterError,
    LegacyValidationError,
)
from motoshop_api.erp.models import ProductSearchResult
from motoshop_api.erp.pos.comprobantes_foto import (
    ComprobanteFotoError,
    ComprobantesFotoRepo,
    get_comprobantes_foto_repo,
)
from motoshop_api.erp.pos.ventas_abiertas import (
    AlmacenVentasAbiertas,
    VentaNoValida,
    VentaTomada,
    get_almacen_ventas_abiertas,
)
from motoshop_api.erp.repo import ERPRepository, get_erp_repo
from motoshop_api.tenants import Tenant

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pos", tags=["erp-pos-legacy"])

HTTP_422 = status.HTTP_422_UNPROCESSABLE_CONTENT
HTTP_409 = status.HTTP_409_CONFLICT

UUID_V4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

#: The POS payment method -> the legacy ``formapago.codpag``.
PAYMENT_FORM_BY_METHOD = {
    "EFECTIVO": "F01",
    "EFECTIVO ": "F01",
    "CASH": "F01",
    "DATAFONO": "F03",
    "TARJETA": "F03",
    "CARD": "F03",
    "CREDITO": "F10",
    "CREDIT": "F10",
}

#: The consumer final NIT used when the POS does not capture a client.
DEFAULT_CLIENT_NIT = "222222222"
_CONSUMIDOR_FINAL_NITS = ("222222222", "222222222222")


class PosSaleItem(BaseModel):
    """One line of the POS cart (the legacy field names)."""

    model_config = ConfigDict(extra="ignore")

    product: dict[str, Any] = Field(default_factory=dict)
    candet: Decimal = Field(default=Decimal("1"), gt=0)
    valuni: Decimal = Field(default=Decimal("0"), ge=0)
    dctpes: Decimal = Field(default=Decimal("0"), ge=0)
    ivapes: Decimal = Field(default=Decimal("0"), ge=0)
    ipopes: Decimal = Field(default=Decimal("0"), ge=0)
    dctpor: Decimal = Field(default=Decimal("0"), ge=0)
    ivapor: Decimal = Field(default=Decimal("0"), ge=0)
    ipopor: Decimal = Field(default=Decimal("0"), ge=0)
    notes: str | None = None


class PosSalePayment(BaseModel):
    """One payment of the POS sale."""

    model_config = ConfigDict(extra="ignore")

    method: str = "EFECTIVO"
    amount: Decimal = Field(default=Decimal("0"))
    reference: str | None = None
    bank: str | None = None


class PosSaleCustomer(BaseModel):
    """The POS customer (``customer.nit`` is the legacy ``nitter``)."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    nit: str | None = None
    name: str | None = None


class PosSaleCreate(BaseModel):
    """The payload the POS screen posts to ``/api/pos/sales``."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    documentType: str | None = None
    documentNumber: str | None = None
    customer: PosSaleCustomer = Field(default_factory=PosSaleCustomer)
    items: list[PosSaleItem] = Field(default_factory=list)
    totals: dict[str, Any] = Field(default_factory=dict)
    payments: list[PosSalePayment] = Field(default_factory=list)
    sessionId: str | None = None
    cashier: str | None = None
    #: NIT de SgHermes del cajero elegido en la caja (ver ``GET /api/pos/cajeros``).
    #: Vacío: el cajero es el usuario con sesión, como siempre.
    cajero_nit: str | None = Field(default=None, max_length=20)
    notes: str | None = None
    tenant: str | None = None
    #: Pestaña de la caja de donde sale la venta (ver `ventas_abiertas.py`):
    #: si el admin se la llevó a su caja, aquí ya no se factura.
    venta_abierta_id: str | None = None
    #: Hora de la caja al cobrar (ISO). Sólo cuenta si la venta quedó pendiente.
    createdAt: str | None = None
    #: La caja lo pone al dejarla en "Ventas pendientes de envío".
    offline: bool | None = None


def _hora_de_cobro(sale: PosSaleCreate) -> datetime.datetime | None:
    """Cuándo se cobró una venta que quedó pendiente, en la hora de esta PC.

    ``None`` en una venta normal: esa lleva la hora de la PC, como siempre, y
    no depende del reloj de la caja.
    """
    if not sale.offline or not sale.createdAt:
        return None
    try:
        cobrada = datetime.datetime.fromisoformat(sale.createdAt.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if cobrada.tzinfo is None:
        return None
    return cobrada.astimezone().replace(tzinfo=None, microsecond=0)


def _fechar(
    sale: PosSaleCreate, invoice: InvoiceCreate, ahora: datetime.datetime
) -> tuple[InvoiceCreate, datetime.datetime | None]:
    """La factura y la hora que debe llevar (``None`` = la actual).

    Una pendiente que se envía el mismo día lleva la hora en que se cobró. Si
    se envía otro día queda con la fecha del envío, para no meter ventas en un
    día que ya se cerró, y la hora real va en las observaciones.
    """
    cobrada = _hora_de_cobro(sale)
    if cobrada is None or cobrada > ahora:
        return invoice, None
    if cobrada.date() == ahora.date():
        return invoice, cobrada
    nota = f"Cobrada el {cobrada:%d/%m/%Y %H:%M}. {invoice.obsfven or ''}".strip()[:120]
    return invoice.model_copy(update={"obsfven": nota}), None


def _sku_of(item: PosSaleItem) -> str:
    product = item.product or {}
    for key in ("sku", "codprod", "product_id", "id"):
        value = product.get(key)
        if value:
            return str(value)
    return str(item.product.get("sku") or "")


def _cashier_label(actor: Any) -> str:
    """Resolve stored login ids to the current human-readable cashier name."""
    return cashier_label(actor)


def _name_of(item: PosSaleItem) -> str:
    product = item.product or {}
    return str(product.get("name") or item.notes or "")


def _unit_of(item: PosSaleItem) -> str:
    product = item.product or {}
    unit = str(product.get("unit") or "UND").strip()
    return unit[:3] or "UND"


def _form_of(method: str, repo: Any = None) -> str:
    key = str(method or "EFECTIVO").strip().upper()
    if key in {"TRANSFERENCIA", "TRANSFER"}:
        store = getattr(repo, "store", None)
        resolver = getattr(store, "find_bank_consignment_form", None)
        try:
            form = resolver() if callable(resolver) else None
        except Exception as exc:
            logger.exception("pos.payment_form_catalog_unavailable")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "message": "No se pudo consultar el catálogo de formas de pago de SgHermes. Intenta de nuevo.",
                    "code": "payment_form_catalog_unavailable",
                    "retryable": True,
                },
            ) from exc
        codpag = str((form or {}).get("codpag") or "").strip()
        if not codpag:
            raise HTTPException(
                status_code=HTTP_422,
                detail={
                    "message": "El catálogo de SgHermes no tiene una forma única llamada CONSIGNACIÓN BANCO.",
                    "fields": {"payments": "Revisa la forma de pago CONSIGNACIÓN BANCO en el catálogo del negocio."},
                },
            )
        return codpag
    return PAYMENT_FORM_BY_METHOD.get(key, "F01")


def _resolve_client_nit(
    raw_nit: str | None, raw_id: str | None, repo: Any = None
) -> str:
    """Resolve customer NIT and bridge 9-digit/12-digit Consumidor Final."""
    client_nit = (raw_nit or raw_id or "").strip()
    if client_nit.upper().startswith("CF-"):
        client_nit = client_nit[3:]
    candidate = client_nit or DEFAULT_CLIENT_NIT
    if candidate in _CONSUMIDOR_FINAL_NITS:
        store = getattr(repo, "store", None)
        terceros = getattr(store, "terceros", None)
        if terceros is not None and terceros.get(candidate) is None:
            alternate = "222222222" if candidate == "222222222222" else "222222222222"
            if terceros.get(alternate) is not None:
                return alternate
    return candidate


def _to_invoice(
    sale: PosSaleCreate,
    *,
    nitvend: str,
    codcaj: str,
    repo: Any = None,
    venfven: str | None = None,
    codemp: str | None = None,
) -> InvoiceCreate:
    """Map the POS payload onto the invoice contract."""
    lines = [
        InvoiceLineIn(
            codprod=_sku_of(item),
            nomdet=_name_of(item),
            candet=item.candet,
            valuni=item.valuni,
            dctpes=item.dctpes,
            ivapes=item.ivapes,
            ipopes=item.ipopes,
            dctpor=item.dctpor,
            ivapor=item.ivapor,
            ipopor=item.ipopor,
            codmed=_unit_of(item),
        )
        for item in sale.items
    ]
    payments = [
        InvoicePaymentIn(
            codpag=_form_of(payment.method, repo),
            amount=payment.amount,
            referencia=payment.reference,
        )
        for payment in sale.payments
        if payment.amount > 0
    ]
    resolved_nit = _resolve_client_nit(
        sale.customer.nit, sale.customer.id, repo=repo
    )
    return InvoiceCreate(
        nitter=resolved_nit,
        nomclien=(sale.customer.name or "").strip()[:120] or None,
        nitvend=nitvend,
        venfven=venfven,
        codemp=codemp,
        codcaj=codcaj,
        obsfven=sale.notes,
        lines=lines,
        payments=payments,
        client_totals=None,
    )


def _resolve_seller(repo: Any) -> str:
    """The company's own NIT (``terceros.emppro = 'SI'``): the seller when the
    user has no SgHermes NIT and the business allows it."""
    store = getattr(repo, "store", None)
    resolver = getattr(store, "company_nit", None)
    if callable(resolver):
        nit = resolver()
        if nit:
            return str(nit)
    return DEFAULT_CLIENT_NIT


@dataclass(frozen=True)
class PosSeller:
    """Who sold, as SgHermes stores it in ``facventas``."""

    nitvend: str
    venfven: str | None = None
    codemp: str | None = None
    #: True cuando la caja eligió otro cajero distinto del usuario con sesión.
    elegido: bool = False


def _seller_error(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=HTTP_422,
        detail={"message": message, "code": code, "fields": {"nitvend": message}},
    )


def _nombre_visible(nombre: str | None) -> str:
    """El nombre de SgHermes sin los espacios dobles de ``nomcom``."""
    return " ".join(str(nombre or "").split())


def _puede_ser_cajero(vista: dict) -> bool:
    """Vendedor o empleado de SgHermes (``venter``/``empter``) y activo."""
    return bool(vista.get("activo")) and bool(vista.get("vendedor") or vista.get("empleado"))


def _tercero_de_sghermes(terceros: Any, nit: str) -> dict | None:
    """El tercero ``nit`` como lo ve la administración de usuarios, o ``None``."""
    if terceros is None or not nit:
        return None
    for vista in terceros.sellers(search=nit, limit=5):
        if vista.get("nitter") == nit:
            return vista
    return None


def usuario_del_negocio(usuario: User, tenant_id: str) -> bool:
    """¿El usuario entra a este negocio? (YAML heredado sin lista: a todos)."""
    if usuario.source == "legacy" and not usuario.tenants_allowed:
        return True
    return tenant_id in usuario.tenants_allowed


def _usuarios_con_nit(tenant_id: str) -> dict[str, User]:
    """Usuarios activos de la app con NIT de SgHermes en este negocio, por NIT."""
    por_nit: dict[str, User] = {}
    for usuario in sorted(get_all_users().values(), key=lambda u: u.username):
        nit = usuario.hermes_nit(tenant_id)
        if not nit or nit in por_nit or not usuario.active:
            continue
        if usuario_del_negocio(usuario, tenant_id):
            por_nit[nit] = usuario
    return por_nit


def _ve_usuarios_de_la_app(user: User) -> bool:
    """Sólo el admin elige entre los usuarios de la app (pedido del 2026-12-16).

    Los demás roles eligen sólo entre los vendedores de SgHermes: la lista de
    usuarios es de la administración de usuarios, que es del admin.
    """
    return user.role == "admin"


def _nombre_del_cajero(nit: str, nombre_sghermes: str | None, usuarios: dict[str, User]) -> str:
    """Cómo se ve un cajero: con el nombre de su usuario de la app si tiene uno
    con ese NIT (el mismo que sale cuando él vende), si no como en SgHermes."""
    usuario = usuarios.get(nit)
    if usuario is not None:
        return _cashier_label(usuario.username)
    return _nombre_visible(nombre_sghermes)


def _resolve_pos_seller(
    repo: Any,
    user: User,
    tenant: Tenant,
    cajero_nit: str | None = None,
    terceros: Any = None,
) -> PosSeller:
    """The seller of a POS sale: the signed-in user, or the cashier picked at the till.

    SgHermes writes the seller's NIT in ``nitvend``, the seller's ``nomcom`` in
    ``venfven`` and the operator's NIT in ``codemp``. With the user's SgHermes
    NIT for this business, all three are that third party. Without it, a
    business that always invoices with a seller (``vendedor_obligatorio``)
    rejects the sale; the others keep the company as the seller.

    ``cajero_nit`` is the cashier picked in the POS (2026-12-16): any active
    SgHermes seller or employee of the business and, for an admin, also any
    app user with a SgHermes NIT here. All three columns then carry that
    person; the signed-in user stays in ``app_doc_journal.actor``.
    """
    linked = user.hermes_nit(tenant.id)
    elegido = str(cajero_nit or "").strip()
    if elegido and elegido != linked:
        vista = _tercero_de_sghermes(terceros, elegido)
        permitido = (
            vista is not None
            and bool(vista.get("activo"))
            and (
                _puede_ser_cajero(vista)
                or (_ve_usuarios_de_la_app(user) and elegido in _usuarios_con_nit(tenant.id))
            )
        )
        if vista is None or not permitido:
            mensaje = (
                f"El cajero elegido (NIT {elegido}) no es vendedor ni empleado activo "
                f"en SgHermes de {tenant.nombre}. Elige otro cajero en la caja."
            )
            raise HTTPException(
                status_code=HTTP_422,
                detail={
                    "message": mensaje,
                    "code": "pos_cajero_invalido",
                    "fields": {"cajero_nit": "no es cajero activo"},
                },
            )
        return PosSeller(
            nitvend=elegido,
            venfven=str(vista.get("nombre") or "").strip() or None,
            codemp=elegido,
            elegido=True,
        )
    if not linked:
        if tenant.erp.vendedor_obligatorio:
            raise _seller_error(
                "pos_seller_required",
                f"Tu usuario no tiene NIT de vendedor de SgHermes para {tenant.nombre}. "
                "Pide a un administrador que lo agregue en Administración de usuarios "
                "antes de facturar.",
            )
        return PosSeller(nitvend=_resolve_seller(repo))

    sellers = getattr(getattr(repo, "store", None), "sellers", None)
    row = sellers.get(linked) if sellers is not None else None
    if row is None:
        raise _seller_error(
            "pos_seller_not_found",
            f"Tu usuario está vinculado al NIT {linked}, que no existe en los terceros "
            f"de SgHermes de {tenant.nombre}. Pide a un administrador que lo corrija "
            "en Administración de usuarios.",
        )
    if str(row.get("inater") or "NO").strip().upper() == "SI":
        raise _seller_error(
            "pos_seller_inactive",
            f"El tercero {linked} vinculado a tu usuario está inactivo en SgHermes de "
            f"{tenant.nombre}. Pide a un administrador que lo revise.",
        )
    return PosSeller(nitvend=linked, venfven=seller_name(row) or None, codemp=linked)


@router.post("/sales", status_code=201)
def create_pos_sale(
    sale: PosSaleCreate,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    x_idempotency_key: Annotated[str | None, Header(alias="X-Idempotency-Key")] = None,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: FakeInvoicesRepo | RealInvoicesRepo = Depends(get_invoices_repo),
    ventas_abiertas: AlmacenVentasAbiertas | None = Depends(get_almacen_ventas_abiertas),
    terceros: Any = Depends(get_terceros_repo),
) -> dict:
    """Create a POS sale in the legacy ledger (the transactional engine).

    The POS screen sends its own idempotency id in ``X-Idempotency-Key``;
    both header names are accepted. The response's ``cajero`` is who the
    invoice carries, so the receipt prints the same name.
    """
    key = idempotency_key or x_idempotency_key or sale.id
    if key and not UUID_V4_RE.match(key):
        # The POS ids are UUIDs, but the screen may use another shape: the
        # engine only needs a stable, non-empty key for the replay.
        key = key or None
    return registrar_venta_pos(
        sale,
        key,
        tenant=tenant,
        user=user,
        vendedor=user,
        repo=repo,
        ventas_abiertas=ventas_abiertas,
        terceros=terceros,
    )


def registrar_venta_pos(
    sale: PosSaleCreate,
    key: str | None,
    *,
    tenant: Tenant,
    user: User,
    vendedor: User,
    repo: Any,
    ventas_abiertas: AlmacenVentasAbiertas | None,
    terceros: Any,
) -> dict:
    """Factura la venta en SgHermes y arma la respuesta que imprime la tirilla.

    ``user`` es quien la registra (queda en la auditoría) y ``vendedor`` quien
    la cobró (queda en la factura). Son el mismo en la caja; distintos cuando
    el admin envía una venta pendiente de otra caja.
    """
    if not sale.items:
        raise HTTPException(
            status_code=HTTP_422,
            detail={"message": "La venta no tiene líneas", "fields": {"items": "vacío"}},
        )
    # Devuelve el código de caja REAL que queda escrito en facventas, no el
    # default crudo del tenant. El repo persiste LEGACY_CASH_REGISTER ("C1")
    # cuando el payload trae el placeholder "01"/vacío (ver invoicing/repo.py).
    raw_caja = str(getattr(tenant.erp, "caja", "01") or "01").strip()
    codcaj = LEGACY_CASH_REGISTER if raw_caja in ("", "01") else raw_caja[:4]
    # The body's `cashier` is display text only: the seller comes from the
    # authenticated user, or from `cajero_nit` once the server checks that
    # NIT is an active seller or employee of this business in SgHermes.
    seller = _resolve_pos_seller(
        repo, vendedor, tenant, cajero_nit=sale.cajero_nit, terceros=terceros
    )
    invoice = _to_invoice(
        sale,
        nitvend=seller.nitvend,
        venfven=seller.venfven,
        codemp=seller.codemp,
        codcaj=codcaj,
        repo=repo,
    )
    invoice, cobrada_en = _fechar(sale, invoice, datetime.datetime.now())
    venta_abierta = _reservar_venta_abierta(ventas_abiertas, tenant, sale, vendedor)
    try:
        response = _crear_factura(
            repo, invoice, tenant, user, sale, key, ventas_abiertas, venta_abierta, cobrada_en
        )
    except LegacyValidationError as exc:
        raise HTTPException(status_code=HTTP_422, detail=exc.detail()) from exc
    except InactiveMasterError as exc:
        raise HTTPException(status_code=HTTP_422, detail=exc.detail()) from exc
    except PeriodLockedError as exc:
        raise HTTPException(status_code=HTTP_409, detail=str(exc)) from exc
    except ErpSaveFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": str(exc),
                "code": "erp_save_failed",
                "docnum": exc.docnum,
                "retryable": exc.retryable,
            },
        ) from exc
    return {
        "success": True,
        "numfven": response["numfven"],
        "prefven": response["prefven"],
        "codclase": response.get("codclas") or INVOICE_CODCON,
        "codcaj": codcaj,
        "totals": response["totals"],
        "documentNumber": f"{response['prefven']}{response['numfven']}",
        "cajero": {
            "nit": seller.nitvend,
            "nombre": (
                _nombre_del_cajero(seller.nitvend, seller.venfven, _usuarios_con_nit(tenant.id))
                if seller.elegido
                else _cashier_label(vendedor.username)
            ),
            "elegido": seller.elegido,
        },
    }


@router.get("/cajeros")
def list_pos_cajeros(
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    terceros: Any = Depends(get_terceros_repo),
) -> dict:
    """Quién puede ser cajero de una venta en la caja de este negocio.

    Son los vendedores y empleados activos de SgHermes (``venter``/``empter``),
    como en el escritorio, donde cada factura elige su vendedor
    (``origen = "sghermes"``). El admin ve además, aparte, los usuarios de la
    app con NIT de SgHermes en este negocio (``origen = "app"``, con su
    ``usuario``); quien está en los dos aparece una vez, como usuario. Un
    cajero con usuario se ve con el nombre de ese usuario. ``propio`` es el
    NIT vinculado al usuario con sesión: el cajero cuando no se elige otro.
    Lo lee la PC del negocio; sin su MySQL responde 503 y la caja no ofrece
    cambiar de cajero.
    """
    from sqlalchemy.exc import DBAPIError

    from motoshop_api.erp.masters.repo import SELLERS_MAX_LIMIT

    if os.environ.get("RENDER"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "La lista de cajeros sale de la PC del negocio.",
                "code": "cajeros_sin_nodo",
                "retryable": True,
            },
        )
    propio = user.hermes_nit(tenant.id)
    usuarios = _usuarios_con_nit(tenant.id)
    con_usuarios = _ve_usuarios_de_la_app(user)
    try:
        vistas: dict[str, dict] = {}
        for vista in terceros.sellers(search="", limit=SELLERS_MAX_LIMIT):
            nit = str(vista.get("nitter") or "").strip()
            if nit and _puede_ser_cajero(vista):
                vistas[nit] = vista
        # Sirven aunque SgHermes no los marque como vendedor ni empleado: el
        # NIT del usuario con sesión (es con el que ya factura) y, para el
        # admin, los NIT de los usuarios de la app.
        faltan = [propio] if propio else []
        if con_usuarios:
            faltan += list(usuarios)
        for nit in dict.fromkeys(faltan):
            if nit in vistas:
                continue
            vista = _tercero_de_sghermes(terceros, nit)
            if vista is not None and vista.get("activo"):
                vistas[nit] = vista
    except DBAPIError as exc:
        logger.warning(
            "pos.cajeros_no_disponibles tenant=%s error=%s", tenant.id, type(exc).__name__
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "No se pudo leer la lista de cajeros de SgHermes.",
                "code": "cajeros_no_disponibles",
                "retryable": True,
            },
        ) from exc
    cajeros: list[dict] = []
    for nit, vista in vistas.items():
        if con_usuarios and nit in usuarios:
            cajeros.append({
                "nit": nit,
                "nombre": _cashier_label(usuarios[nit].username),
                "origen": "app",
                "usuario": usuarios[nit].username,
            })
        else:
            cajeros.append({
                "nit": nit,
                "nombre": _nombre_del_cajero(nit, vista.get("nombre"), usuarios),
                "origen": "sghermes",
            })
    # Primero los usuarios de la app (sólo el admin los tiene), cada grupo por nombre.
    cajeros.sort(key=lambda c: (c["origen"] != "app", c["nombre"]))
    return {"cajeros": cajeros, "propio": propio or None}


def _reservar_venta_abierta(
    almacen: AlmacenVentasAbiertas | None, tenant: Tenant, sale: PosSaleCreate, user: User
) -> str | None:
    """Marca la pestaña "en cobro"; 409 si el admin ya se la llevó.

    Un problema del archivo de ventas en espera nunca impide facturar.
    """
    if almacen is None or not sale.venta_abierta_id:
        return None
    try:
        almacen.reservar_cobro(tenant.id, sale.venta_abierta_id, user.username)
    except VentaTomada as exc:
        raise HTTPException(
            status_code=HTTP_409,
            detail={
                "message": f"{exc.por_nombre} se llevó esta venta a su caja; aquí no se facturó.",
                "code": "venta_tomada",
                "retryable": False,
            },
        ) from exc
    except (VentaNoValida, sqlite3.Error):
        logger.warning("ventas_abiertas: no se pudo reservar %s", sale.venta_abierta_id)
        return None
    return sale.venta_abierta_id


def _crear_factura(
    repo: Any,
    invoice: Any,
    tenant: Tenant,
    user: User,
    sale: PosSaleCreate,
    key: str | None,
    almacen: AlmacenVentasAbiertas | None,
    venta_abierta: str | None,
    cobrada_en: datetime.datetime | None = None,
) -> dict:
    """Factura y deja la pestaña cobrada (o libre si la factura no salió)."""
    try:
        response = repo.create(
            invoice,
            tenant=tenant.id,
            empresa=tenant.erp.empresa,
            # Mantener el identificador de login para la auditoría; el endpoint
            # de consulta lo transforma al nombre visible del perfil.
            actor=user.username,
            request_id=sale.id or "pos",
            idempotency_key=key,
            cobrada_en=cobrada_en,
        )
    except BaseException:
        if almacen is not None and venta_abierta:
            try:
                almacen.liberar_cobro(tenant.id, venta_abierta)
            except sqlite3.Error:
                logger.warning("ventas_abiertas: no se pudo liberar %s", venta_abierta)
        raise
    if almacen is not None and venta_abierta:
        try:
            almacen.marcar_cobrada(tenant.id, venta_abierta)
        except sqlite3.Error:
            logger.warning("ventas_abiertas: no se pudo cerrar %s", venta_abierta)
    return response


def _consulta_del_respaldo(tenant_id: str):
    """Punto de inyección para las pruebas (ver ``erp.pos.respaldo``)."""
    from motoshop_api.erp.pos.respaldo import consulta_del_respaldo

    return consulta_del_respaldo(tenant_id)


def _ventas_del_respaldo(tenant: Tenant, fecha: datetime.date, limit: int, motivo: str) -> dict:
    from motoshop_api.erp.pos.respaldo import ventas_del_respaldo

    try:
        consultar = _consulta_del_respaldo(tenant.id)
        return ventas_del_respaldo(consultar, fecha, limit, motivo=motivo)
    except HTTPException:
        raise
    except Exception as exc:
        # DuckDBNotReadyError (descarga de R2 tras un reinicio) ya tiene su 503
        # "loading": se deja pasar para que el cliente reintente.
        from motoshop_api.metrics.repo_duckdb import DuckDBNotReadyError

        if isinstance(exc, DuckDBNotReadyError):
            raise
        logger.warning(
            "pos_sales_backup_unavailable tenant=%s error=%s", tenant.id, type(exc).__name__
        )
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "respaldo_no_disponible",
                "message": (
                    "La PC del negocio no responde y el respaldo de la nube no se pudo "
                    "leer. Reintenta en unos minutos."
                ),
                "retryable": True,
            },
        ) from exc


@router.get("/sales")
def list_pos_sales(
    fecha: datetime.date = Query(...),
    limit: Annotated[int, Query(ge=1, le=500)] = 300,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
) -> dict:
    """Todas las facturas del día (POS web y SgHermes) y las anuladas, con detalle.

    Se listan las facturas vigentes del día (`estfven='B'`, sin las notas de
    devolución S16, el mismo criterio que las ventas del día en métricas), más
    las que creó el motor aunque tengan otro estado. El journal de escritura
    marca el origen: ``"POS web"`` si la creó el motor, ``"SgHermes"`` si se
    facturó en el escritorio. Las anuladas también se leen desde
    `facventas.estfven='A'` y su auditoría en `motanudoc`, para incluir las
    anulaciones hechas directamente en SgHermes. La fecha de consulta acepta
    tanto la fecha de venta como la de anulación.

    Sin la MySQL del negocio (Render, o la PC con la base caída) responde con
    el respaldo de la nube: todas las facturas del día que la PC alcanzó a
    subir, con ``fuente = "respaldo"`` (ver ``erp.pos.respaldo``).

    Los importes viajan como **texto** (nunca `float`), igual que el resto de la
    API del ERP.
    """
    if os.environ.get("RENDER"):
        return _ventas_del_respaldo(tenant, fecha, limit, motivo="sin_pc")
    try:
        respuesta = _ventas_en_vivo(fecha, limit, tenant)
    except sqlalchemy.exc.OperationalError as exc:
        logger.warning(
            "pos_sales_live_unavailable tenant=%s error=%s", tenant.id, type(exc).__name__
        )
        return _ventas_del_respaldo(tenant, fecha, limit, motivo="mysql_caida")
    respuesta["fuente"] = "en_vivo"
    return respuesta


def _cajero_de_la_venta(doc: dict, tenant_id: str) -> tuple[str, str | None]:
    """El cajero de una factura y, si la caja eligió otro, quién la registró.

    El journal guarda el login que registró la venta. Cuando la caja eligió
    otro cajero, ese cajero es el vendedor y el operador de la factura
    (``nitvend`` = ``codemp``) y su NIT no es el vinculado a ese login: el
    cajero es entonces ``venfven`` (o el nombre de su usuario de la app, como
    en la tirilla) y el login queda como quien la registró.
    """
    etiqueta = _cashier_label(doc.get("actor"))
    if doc.get("journal_id") is None:
        return etiqueta, None
    nit = str(doc.get("nitvend") or "").strip()
    nombre = _nombre_visible(doc.get("venfven"))
    if not nit or not nombre or nit != str(doc.get("codemp") or "").strip():
        return etiqueta, None
    usuario = get_user_by_username(str(doc.get("actor") or "").strip())
    if usuario is not None and usuario.hermes_nit(tenant_id) == nit:
        return etiqueta, None
    return _nombre_del_cajero(nit, nombre, _usuarios_con_nit(tenant_id)), etiqueta


def _ventas_en_vivo(fecha: datetime.date, limit: int, tenant: Tenant) -> dict:
    from sqlalchemy import text

    from motoshop_api.db.engine import get_engine

    sql_docs = text(
        """
        SELECT f.numfven, f.codclas, f.prefven, f.fecfven, f.nitter, f.clifven,
               f.nitvend, f.venfven, f.codemp,
               f.codcaj, f.codpag, fp.forpag AS nombre_formapago,
               f.totfven, f.estfven,
               j.id AS journal_id, j.actor, j.status, j.idempotency_key,
               m.fecha_anulacion
        FROM facventas f
        LEFT JOIN formapago fp ON fp.codpag = f.codpag
        LEFT JOIN app_doc_journal j
          ON f.codclas = j.codclas AND f.numfven = CAST(j.docnum AS CHAR)
         AND j.tenant = :tenant
         AND j.status IN ('COMMITTED', 'ANNULLED')
         AND COALESCE(j.doc_type, '') <> 'anulacion_documento'
        LEFT JOIN (
            SELECT codclas, numnum, MAX(fecanu) AS fecha_anulacion
            FROM motanudoc
            WHERE tipo = 'A'
            GROUP BY codclas, numnum
        ) m
          ON m.codclas = f.codclas
         AND CAST(m.numnum AS CHAR) = CAST(f.numfven AS CHAR)
        WHERE (
                DATE(f.fecfven) = :fecha
                AND (
                    j.id IS NOT NULL
                    OR (
                        UPPER(COALESCE(f.estfven, '')) = 'B'
                        AND f.codclas <> 'S16'
                    )
                )
              )
           OR (
                UPPER(COALESCE(f.estfven, '')) = 'A'
                AND (
                    DATE(f.fecfven) = :fecha
                    OR DATE(COALESCE(m.fecha_anulacion, f.fecfven)) = :fecha
                )
              )
        ORDER BY COALESCE(m.fecha_anulacion, f.fecfven) DESC, f.numfven DESC
        LIMIT :limite
        """
    )
    with get_engine().connect() as conn:
        docs = [dict(r._mapping) for r in conn.execute(sql_docs, {
            "tenant": tenant.id, "fecha": fecha.isoformat(), "limite": limit,
        })]

    if not docs:
        return {"fecha": fecha.isoformat(), "ventas": []}

    numeros = [str(d["numfven"]) for d in docs]
    classes = sorted({d["codclas"] for d in docs})
    sql_lineas = text(
        """
        SELECT numfven, codclas, numite, codprod, nomdet, candet, valuni, totdet,
               codbod, codmed
        FROM detfventas
        WHERE codclas IN :clases AND numfven IN :numeros
        ORDER BY numfven, numite
        """
    ).bindparams(bindparam("clases", expanding=True), bindparam("numeros", expanding=True))
    sql_pagos = text(
        """
        SELECT d.numnum, d.codclas, d.codpag, fp.forpag AS forpag, d.valpag, d.estado
        FROM detapago d
        LEFT JOIN formapago fp ON fp.codpag = d.codpag
        WHERE d.codclas IN :clases AND d.numnum IN :numeros
        """
    ).bindparams(bindparam("clases", expanding=True), bindparam("numeros", expanding=True))

    with get_engine().connect() as conn:
        lineas = [
            dict(r._mapping)
            for r in conn.execute(sql_lineas, {"clases": classes, "numeros": numeros})
        ]
        pagos = [
            dict(r._mapping)
            for r in conn.execute(sql_pagos, {"clases": classes, "numeros": numeros})
        ]

    por_doc_lineas: dict[str, list[dict]] = {}
    for fila in lineas:
        por_doc_lineas.setdefault(str(fila["numfven"]), []).append({
            "numite": fila["numite"],
            "codprod": fila["codprod"],
            "nomdet": fila["nomdet"],
            "candet": str(fila["candet"]),
            "valuni": str(fila["valuni"]),
            "totdet": str(fila["totdet"]),
            "codbod": fila["codbod"],
            "codmed": fila["codmed"],
        })
    por_doc_pagos: dict[str, list[dict]] = {}
    for fila in pagos:
        por_doc_pagos.setdefault(str(fila["numnum"]), []).append({
            "codpag": fila["codpag"],
            "forpag": fila["forpag"],
            "valpag": str(fila["valpag"]),
            "estado": fila["estado"],
        })

    ventas = []
    for doc in docs:
        numero = str(doc["numfven"])
        fec = doc["fecfven"]
        cajero, registro = _cajero_de_la_venta(doc, tenant.id)
        ventas.append({
            "numfven": numero,
            "codclase": doc["codclas"],
            "prefijo": doc["prefven"],
            "documento": f"{doc['prefven']}{numero}",
            "fecha": fec.date().isoformat() if hasattr(fec, "date") else str(fec)[:10],
            "hora": fec.strftime("%H:%M") if hasattr(fec, "strftime") else "",
            "cliente": doc["clifven"],
            "nitter": doc["nitter"],
            "vendedor": doc["nitvend"],
            "caja": doc["codcaj"],
            "formapago": doc["nombre_formapago"] or doc["codpag"],
            "total": str(doc["totfven"]),
            "estado": doc["estfven"],
            "cajero": cajero,
            # Usuario con sesión que registró la venta, sólo si eligió otro cajero.
            "registro": registro,
            "anulada": (
                str(doc["status"] or "").upper() == "ANNULLED"
                or str(doc["estfven"] or "").upper() == "A"
            ),
            "fecha_anulacion": (
                doc["fecha_anulacion"].isoformat()
                if hasattr(doc["fecha_anulacion"], "isoformat")
                else str(doc["fecha_anulacion"] or "") or None
            ),
            "origen": "POS web" if doc["journal_id"] is not None else "SgHermes",
            "lineas": por_doc_lineas.get(numero, []),
            "pagos": por_doc_pagos.get(numero, []),
        })
    return {"fecha": fecha.isoformat(), "ventas": ventas}


@router.get("/products", response_model=list[ProductSearchResult])
async def list_pos_products(
    q: Annotated[str, Query()] = "",
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: ERPRepository = Depends(get_erp_repo),
) -> list[ProductSearchResult]:
    """Search products for the Web POS counter in active tenant."""
    return repo.search_products(tenant_id=tenant.id, q=q, limit=limit)


_COLUMNAS_CATALOGO = ("sku", "name", "barcode", "price", "stock", "tax_rate", "category")


@router.get("/products/catalog")
def pos_products_catalog(
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: ERPRepository = Depends(get_erp_repo),
) -> dict:
    """Todo el catálogo para que el POS lo guarde y la pistola no espere a la PC.

    Filas como listas (``columnas`` dice el orden) para que miles de productos
    viajen livianos; ``fuente`` dice si salió de MySQL o del respaldo.
    Síncrona a propósito: FastAPI la corre en un hilo y la consulta no frena
    las demás peticiones del nodo.
    """
    productos, fuente = repo.catalog_products(tenant_id=tenant.id)
    return {
        "fuente": fuente,
        "total": len(productos),
        "columnas": list(_COLUMNAS_CATALOGO),
        "filas": [
            [
                p.sku,
                p.name,
                p.barcode,
                float(p.price),
                float(p.stock),
                float(p.tax_rate),
                p.category,
            ]
            for p in productos
        ],
    }


class ProductoPorCodigo(BaseModel):
    producto: ProductSearchResult | None


@router.get("/products/by-code", response_model=ProductoPorCodigo)
def pos_product_by_code(
    code: Annotated[str, Query(min_length=1, max_length=60)],
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: ERPRepository = Depends(get_erp_repo),
) -> ProductoPorCodigo:
    """Producto con ese código o código de barras exacto (``producto: null`` si no existe).

    Igualdad con índice: es lo que necesita la pistola, no un ``LIKE`` sobre
    toda la tabla.
    """
    return ProductoPorCodigo(producto=repo.find_product_by_code(tenant.id, code))


@router.post("/sales/{cod_clase}/{num_documento}/comprobante-foto", status_code=201)
async def upload_comprobante_foto(
    cod_clase: str,
    num_documento: str,
    request: Request,
    fecha: datetime.date = Query(...),
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: ComprobantesFotoRepo = Depends(get_comprobantes_foto_repo),
) -> dict[str, Any]:
    """Guarda la foto opcional del comprobante de transferencia para una venta POS."""
    contenido = await request.body()
    content_type = request.headers.get("content-type") or ""
    try:
        return repo.subir(
            tenant=tenant.id,
            fecha=fecha.isoformat(),
            cod_clase=cod_clase,
            num_documento=num_documento,
            contenido=contenido,
            content_type=content_type,
        )
    except ComprobanteFotoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/comprobantes-foto")
def list_comprobantes_foto(
    fecha: datetime.date = Query(...),
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: ComprobantesFotoRepo = Depends(get_comprobantes_foto_repo),
) -> dict[str, Any]:
    """Lista las facturas del día que tienen foto de comprobante guardada."""
    try:
        fotos = repo.listar(tenant=tenant.id, fecha=fecha.isoformat())
    except ComprobanteFotoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"fecha": fecha.isoformat(), "fotos": fotos}


@router.get("/sales/{cod_clase}/{num_documento}/comprobante-foto")
def get_comprobante_foto(
    cod_clase: str,
    num_documento: str,
    fecha: datetime.date = Query(...),
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: ComprobantesFotoRepo = Depends(get_comprobantes_foto_repo),
) -> Response:
    """Devuelve la foto guardada del comprobante de transferencia."""
    try:
        resultado = repo.obtener(
            tenant=tenant.id,
            fecha=fecha.isoformat(),
            cod_clase=cod_clase,
            num_documento=num_documento,
        )
    except ComprobanteFotoError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if resultado is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No hay foto de comprobante para esta venta.",
        )
    contenido, content_type = resultado
    return Response(
        content=contenido,
        media_type=content_type,
        headers={"Cache-Control": "private, max-age=300"},
    )


# ─── nuevo cliente desde la caja ─────────────────────────────────


class PosCustomerCreate(BaseModel):
    """Alta rápida de un cliente desde la caja (``POST /api/pos/customers``).

    Sólo los datos que pide la caja; el resto lo completa el mismo camino de
    escritura de Maestros → Terceros (``terceros`` + ``tercecorreo``, diario y
    reversión), con los valores que usa SgHermes: tipo de documento DIAN,
    marcado como cliente, activo y sin bloqueo de cartera.
    """

    model_config = ConfigDict(extra="ignore")

    # 13 cédula · 31 NIT · 22 cédula de extranjería (códigos DIAN de SgHermes).
    tipnit: Literal["13", "31", "22"] = "13"
    nitter: str = Field(min_length=3, max_length=15, pattern=r"^\d+$")
    nombres: str = Field(default="", max_length=61)
    apellidos: str = Field(default="", max_length=61)
    razsoc: str = Field(default="", max_length=100)
    dirter: str = Field(default="", max_length=100)
    telter: str = Field(default="", max_length=50)
    email: str | None = Field(default=None, max_length=100)


def _dos_partes(texto: str) -> tuple[str, str]:
    """``"JUAN CARLOS"`` → (``JUAN``, ``CARLOS``); cada parte cabe en 30."""
    palabras = texto.split()
    if not palabras:
        return "", ""
    return palabras[0][:30], " ".join(palabras[1:])[:30]


def pos_customer_to_tercero(body: PosCustomerCreate) -> Any:
    """Traduce el alta de la caja al ``TerceroCreate`` de Maestros."""
    from motoshop_api.erp.masters.schemas import TerceroCreate
    from motoshop_api.erp.masters.validators import TIPNIT_NIT, nit_verification_digit

    nitter = body.nitter.strip()
    razsoc = body.razsoc.strip()
    nomter, nomter2 = _dos_partes(body.nombres)
    apeter, apeter2 = _dos_partes(body.apellidos)
    email = (body.email or "").strip()
    return TerceroCreate(
        nitter=nitter,
        tipnit=body.tipnit,
        # SgHermes guarda el DV del NIT; en cédulas lo deja vacío o lo teclea.
        digter=nit_verification_digit(nitter) if body.tipnit == TIPNIT_NIT else "",
        perjur="J" if razsoc else "N",
        nomter=nomter or None,
        nomter2=nomter2 or None,
        apeter=apeter or None,
        apeter2=apeter2 or None,
        razsoc=razsoc or None,
        dirter=body.dirter.strip(),
        telter=body.telter.strip(),
        cliter="SI",
        cupblo="R",
        inater="NO",
        emails=[email] if email else [],
    )


# Campos de Maestros → campos del formulario de la caja.
_CAMPOS_CAJA = {"nomter": "nombres", "apeter": "apellidos", "emails": "email"}


@router.post("/customers", status_code=201)
def create_pos_customer(
    body: PosCustomerCreate,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    x_request_id: Annotated[str | None, Header(alias="X-Request-Id")] = None,
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(require_erp_write),
    repo: Any = Depends(get_terceros_repo),
    audit: Any = Depends(get_audit_repo),
) -> dict:
    """Crea el cliente en el maestro de terceros de SgHermes desde la caja.

    Lo puede hacer quien vende (admin, gerente, vendedor); editar terceros
    sigue reservado a Maestros (admin/gerente).
    """
    import uuid

    from motoshop_api.erp.masters.router import _log_audit, _validate_idempotency_key
    from motoshop_api.erp.masters.validators import DuplicateMasterError

    _validate_idempotency_key(idempotency_key)
    request_id = x_request_id or str(uuid.uuid4())
    try:
        tercero = pos_customer_to_tercero(body)
        response = repo.create(
            tercero,
            tenant=tenant.id,
            empresa=tenant.erp.empresa,
            actor=user.username,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
    except LegacyValidationError as exc:
        fields = {_CAMPOS_CAJA.get(k, k): v for k, v in exc.fields.items()}
        raise HTTPException(
            status_code=HTTP_422, detail={"message": exc.message, "fields": fields}
        ) from exc
    except DuplicateMasterError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"Ya existe un tercero con el documento {exc.value}",
                "field": "nitter",
                "code": "tercero_existe",
            },
        ) from exc
    except ErpSaveFailed:
        raise  # contrato 503 reintentable (handler en main.py)
    _log_audit(
        audit, user, "create", "tercero", response["nitter"], request_id,
        payload={"before": None, "after": response, "origen": "pos"},
    )
    return response


def _plano(texto: str) -> str:
    """Minúsculas y sin tildes, para comparar como lo hace MySQL (latin1_ci)."""
    import unicodedata

    descompuesto = unicodedata.normalize("NFKD", texto.casefold())
    return "".join(c for c in descompuesto if not unicodedata.combining(c))


@router.get("/customers")
def search_pos_customers(
    search: str = "",
    limit: int = Query(8, ge=1, le=20),
    tenant: Tenant = Depends(require_erp_tenant),
    user: User = Depends(get_current_user),
    repo: Any = Depends(get_terceros_repo),
) -> list[dict]:
    """Busca clientes para la caja por documento o nombre.

    Cada palabra debe aparecer (en cualquier orden: ``perez juan`` encuentra
    ``JUAN CARLOS PEREZ``). El documento exacto va primero, luego los que
    empiezan por lo escrito. Con el permiso de vender basta; Maestros no.
    """
    palabras = [_plano(p) for p in search.split() if p.strip()]
    if not palabras:
        return []
    semilla = max(search.split(), key=len)
    filas = repo.list(search=semilla, limit=60, offset=0)

    buscado = _plano(search.strip())

    def coincide(fila: dict) -> bool:
        texto = _plano(f"{fila.get('nitter') or ''} {fila.get('nomcom') or ''}")
        return all(p in texto for p in palabras)

    def orden(fila: dict) -> tuple[int, str]:
        nit = str(fila.get("nitter") or "")
        nombre = _plano(str(fila.get("nomcom") or ""))
        if nit == search.strip():
            rango = 0
        elif nit.startswith(search.strip()):
            rango = 1
        elif nombre.startswith(buscado):
            rango = 2
        else:
            rango = 3
        return rango, nombre

    encontrados = sorted((f for f in filas if coincide(f)), key=orden)
    campos = ("nitter", "tipnit", "nomcom", "dirter", "telter", "cupblo", "inater")
    return [{c: f.get(c) for c in campos} for f in encontrados[:limit]]
