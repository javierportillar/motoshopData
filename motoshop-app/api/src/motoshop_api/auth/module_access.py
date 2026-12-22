"""Central authorization policy for module-scoped API routes.

The key uses the HTTP method and FastAPI's *route template* (not the concrete
request path). Keeping the policy here makes omissions detectable in CI and
prevents a newly added authenticated endpoint from silently becoming visible to
every managed user.
"""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import Depends, HTTPException, Request, status
from starlette.routing import Match

from motoshop_api.auth.deps import authorize_modules, get_current_user
from motoshop_api.auth.users import User

RouteKey = tuple[str, str]

ASSISTANT_DOMAIN_MODULES: dict[str, str] = {
    "sales": "ventas-summary", "purchases": "ventas-summary", "inventory": "inventario",
    "abc": "abc", "dormant_products": "dormidos", "alerts": "alerts", "forecasts": "forecast",
    "analyses": "analisis", "expenses": "analisis", "expiry": "expiry-lots",
}

ASSISTANT_TOOL_DOMAINS: dict[str, frozenset[str]] = {
    "get_kpis_today": frozenset({"sales"}),
    "get_kpis_month": frozenset({"sales"}),
    "get_top_skus": frozenset({"sales"}),
    "get_top_productos_periodo": frozenset({"sales"}),
    "get_productos_para_reponer": frozenset({"purchases", "sales", "inventory"}),
    "get_productos_catalogo": frozenset({"inventory"}),
    "get_dormidos": frozenset({"dormant_products"}),
    "get_alerts_by_urgency": frozenset({"alerts"}),
    "get_vendedor_performance": frozenset({"analyses"}),
    "get_inventory_value": frozenset({"inventory"}),
    "compare_periods": frozenset({"sales"}),
    "get_abc_distribution": frozenset({"abc"}),
    "get_forecast_summary": frozenset({"forecasts"}),
    "get_data_freshness": frozenset(ASSISTANT_DOMAIN_MODULES),
    "get_ultima_compra": frozenset({"purchases"}),
    "get_compras_recientes": frozenset({"purchases"}),
    "get_compras_periodo": frozenset({"purchases"}),
    "get_top_compras_periodos": frozenset({"purchases"}),
    "buscar_compras_por_proveedor": frozenset({"purchases"}),
    "get_producto_detalle": frozenset({"purchases", "inventory", "products"}),
    "get_detalle_compra": frozenset({"purchases"}),
    "analizar_compras_periodo": frozenset({"purchases", "sales", "inventory"}),
    "evaluar_compra_planeada": frozenset({"purchases", "sales", "inventory"}),
    "get_analisis_modulo": frozenset({"analyses", "forecasts"}),
    "search_products": frozenset({"inventory"}),
    "get_productos_comportamiento": frozenset({"inventory", "sales"}),
    "get_top_clientes": frozenset({"sales"}),
    "get_inventario_por_bodega": frozenset({"inventory"}),
    "get_abc_xyz_distribution": frozenset({"abc"}),
    "get_cohortes_clientes": frozenset({"sales"}),
    "get_drift_alerts": frozenset({"forecasts"}),
    "search_business_knowledge": frozenset({"analyses"}),
    "generate_report": frozenset({"sales", "inventory", "dormant_products", "alerts"}),
    "get_cash_closure": frozenset({"sales"}),
    "get_expiry_alerts": frozenset({"expiry"}),
    "get_inventario_overview": frozenset({"inventory"}),
    "get_listado_productos": frozenset({"inventory"}),
    "get_proveedores_resumen": frozenset({"purchases"}),
    "get_clientes_recurrentes": frozenset({"sales"}),
    "get_estado_pipeline": frozenset(ASSISTANT_DOMAIN_MODULES),
    # Asistente v3 (solo con el interruptor sql_lectura).
    "consultar_datos_sql": frozenset({"analyses"}),
    "describir_tablas_sql": frozenset({"analyses"}),
}

ASSISTANT_TOOLS_REQUIRE_ALL_DOMAINS = frozenset({
    "analizar_compras_periodo",
    "evaluar_compra_planeada",
    "get_productos_para_reponer",
})


def assistant_tool_allowed(tool_name: str, allowed_domains: set[str] | frozenset[str]) -> bool:
    """Return whether an authenticated assistant context may invoke a tool."""
    required_domains = ASSISTANT_TOOL_DOMAINS.get(tool_name, frozenset())
    granted_domains = set(allowed_domains)
    if tool_name in ASSISTANT_TOOLS_REQUIRE_ALL_DOMAINS:
        return required_domains <= granted_domains
    return bool(required_domains & granted_domains)


def assistant_domains_for_user(user: User, enabled_features: list[str]) -> set[str]:
    configured = {
        domain
        for domain, module in ASSISTANT_DOMAIN_MODULES.items()
        if module in enabled_features
        or (domain in {"sales", "purchases"} and "sales" in enabled_features)
        or (domain == "inventory" and "stock" in enabled_features)
    }
    if user.role == "admin" or (user.source == "legacy" and user.allowed_modules is None):
        return configured
    granted = set(user.allowed_modules or [])
    return {
        domain
        for domain in configured
        if ASSISTANT_DOMAIN_MODULES[domain] in granted
        or (domain in {"sales", "purchases"} and "sales" in granted)
    }


def _routes(module: str, *paths: str) -> dict[RouteKey, tuple[str, ...]]:
    return {("GET", path): (module,) for path in paths}


# One route may list several modules: access is OR, matching require_module.
ROUTE_MODULES: dict[RouteKey, tuple[str, ...]] = {
    # Pipeline observability
    **_routes(
        "pipeline-observability",
        "/api/admin/pipeline/runs",
        "/api/admin/pipeline/runs/{run_id}",
        "/api/admin/pipeline/summary",
        "/api/admin/pipeline/actividad",
        "/api/admin/data/status",
    ),
    # Product, stock, expiry and inventory analysis
    **_routes(
        "inventario",
        "/api/products",
        "/api/products/search-semantic",
        "/api/products/{sku}",
        "/api/products/{sku}/movements",
        "/api/products/{sku}/stock",
        "/api/metrics/inventory-detail",
        "/api/metrics/inventory-discrepancies",
        "/api/metrics/inventory-summary",
        "/api/metrics/inventory-overview",
        "/api/metrics/product-analytics",
        "/api/metrics/product-detail",
        "/api/metrics/product-abc-map",
        "/api/metrics/abc-segmentation",
        "/api/metrics/abc-detalle",
        "/api/metrics/dormidos",
        "/api/metrics/productos-zombie",
        "/api/metrics/salud-catalogo",
        "/api/metrics/vendor-data-flag",
        "/api/metrics/inventario-overview",
        "/api/expiry/lots",
        "/api/expiry/alerts",
    ),
    ("POST", "/api/expiry/receipts"): ("inventario",),
    ("PATCH", "/api/expiry/lots/{lot_id}"): ("inventario",),
    ("DELETE", "/api/expiry/lots/{lot_id}"): ("inventario",),
    ("POST", "/api/expiry/lots/{lot_id}/adjustments"): ("inventario",),
    # Movements: sales and purchases share the same UI surface.
    **_routes(
        "ventas-summary",
        "/api/sales/recent",
        "/api/metrics/sales-summary",
        "/api/metrics/sales-summary-v2",
        "/api/metrics/sales-daily-month",
        "/api/metrics/sales-daily",
        "/api/metrics/sales-monthly",
        "/api/metrics/sales-historical-products",
        "/api/metrics/sales-day-detail",
        "/api/metrics/sales-month-detail",
        "/api/metrics/sales-day-invoices",
        "/api/metrics/cash-closure",
        "/api/metrics/clientes",
        "/api/metrics/clientes/{customer_id}/perfil",
        "/api/metrics/clientes/{customer_id}/facturas",
        "/api/metrics/payments-history",
        "/api/metrics/purchases-day-detail",
        "/api/metrics/sales-historical",
        "/api/metrics/sales-history-extended",
        "/api/metrics/sales-trend",
        "/api/metrics/compras-overview",
        "/api/metrics/compras-historico",
        "/api/metrics/compras-por-proveedor",
        "/api/metrics/purchases-day-grouped",
        "/api/metrics/compras-proveedor-detalle",
        "/api/metrics/compras-proveedor-perfil",
        "/api/metrics/compras-buscar",
        "/api/purchase-assessments",
        "/api/purchase-assessments/invoice",
    ),
    ("POST", "/api/purchase-assessments/{assessment_id}/retry"): ("ventas-summary",),
    # Forecast/projection
    **_routes(
        "forecast",
        "/api/metrics/forecast-categoria",
        "/api/forecast/{sku}",
    ),
    ("GET", "/api/metrics/sales-forecast-monthly"): ("analisis", "forecast"),
    ("POST", "/api/forecast/cache/clear"): ("forecast",),
    # Alerts, notifications and user alert actions
    **_routes("alerts", "/api/alerts/stockout", "/api/alerts/actions/me"),
    ("POST", "/api/alerts/cache/clear"): ("alerts",),
    ("POST", "/api/alerts/{alert_id}/action"): ("alerts",),
    ("POST", "/api/api/push/subscribe"): ("alerts",),
    ("POST", "/api/api/push/unsubscribe"): ("alerts",),
    # Decisions and actionable purchase planning
    **_routes("decisiones", "/api/metrics/plan-compras"),
    **_routes("acciones", "/api/purchase-plans", "/api/purchase-plans/{plan_id}"),
    ("POST", "/api/purchase-plans"): ("acciones",),
    ("PATCH", "/api/purchase-plans/{plan_id}/status"): ("acciones",),
    ("GET", "/api/metrics/recommendations"): ("decisiones", "acciones"),
    # Analysis, expenses and the general Q&A tool
    **_routes(
        "analisis",
        "/api/metrics/horas-pico",
        "/api/metrics/analisis-balance",
        "/api/metrics/heatmap-dia-hora",
        "/api/metrics/analisis-productos",
        "/api/metrics/analisis-proveedores",
        "/api/gastos/categorias",
        "/api/gastos",
        "/api/gastos/fuentes",
    ),
    ("POST", "/api/gastos"): ("analisis",),
    ("PUT", "/api/gastos/reglas"): ("analisis",),
    ("POST", "/api/gastos/copiar"): ("analisis",),
    ("PATCH", "/api/gastos/{gasto_id}"): ("analisis",),
    ("DELETE", "/api/gastos/{gasto_id}"): ("analisis",),
    ("POST", "/api/llm/qa/chat"): ("chat-ia",),
    **_routes(
        "chat-ia",
        "/api/llm/chat/conversations",
        "/api/llm/chat/conversations/{conversation_id}/messages",
    ),
    ("POST", "/api/llm/chat/conversations"): ("chat-ia",),
    ("PATCH", "/api/llm/chat/conversations/{conversation_id}"): ("chat-ia",),
    ("POST", "/api/llm/chat/answers/{answer_id}/feedback"): ("chat-ia",),
    # Dedicated analysis surfaces
    **_routes("cohortes", "/api/metrics/cohortes", "/api/metrics/cohortes-detail"),
    **_routes(
        "vendedores",
        "/api/metrics/vendedores-summary",
        "/api/metrics/vendedores-ventas-diarias",
        "/api/metrics/vendedores-ventas-mensuales",
    ),
    **_routes("drift", "/api/metrics/drift-summary"),
    # Data catalog
    **_routes(
        "data-catalog",
        "/api/admin/data/catalog",
        "/api/admin/data/catalog/{table_name}",
        "/api/admin/data/lineage",
    ),
    ("POST", "/api/llm/forecast/explain"): ("forecast",),
    # Admin-only metrics cache invalidation.
    ("POST", "/api/metrics/cache/clear"): ("pipeline-observability",),
}


# Routes intentionally outside module RBAC. They remain protected by the stated
# independent policy. This is exported so the CI coverage test audits the list.
ROUTE_MODULE_EXCEPTIONS: Mapping[RouteKey, str] = {
    ("GET", "/api/reports/download/{report_id}"): (
        "report route rechecks bearer, tenant, and user ownership"
    ),
    ("POST", "/api/auth/login"): "public credential exchange",
    ("POST", "/api/auth/refresh"): "public refresh-token exchange",
    ("GET", "/api/auth/me"): "authenticated session/module bootstrap",
    ("GET", "/api/health/ready"): "public readiness probe",
    ("GET", "/api/health/data-freshness"): "public data freshness probe",
    # Bank scraper agent control plane: every route requires the shared
    # X-Node-Token and is not a human-user/module surface.
    ("POST", "/api/erp/bank/node/heartbeat"): "bank node agent requires X-Node-Token",
    ("POST", "/api/erp/bank/node/claim"): "bank node agent requires X-Node-Token",
    ("POST", "/api/erp/bank/node/lock/renew"): "bank node agent requires X-Node-Token",
    ("POST", "/api/erp/bank/node/lock/release"): "bank node agent requires X-Node-Token",
    ("POST", "/api/erp/bank/node/jobs/{job_id}/progress"): "bank node agent requires X-Node-Token",
    ("POST", "/api/erp/bank/node/jobs/{job_id}/result"): "bank node agent requires X-Node-Token",
    ("GET", "/api/erp/bank/node/status"): "bank node agent requires X-Node-Token",
    ("POST", "/api/admin/data/refresh"): "admin JWT or machine refresh token",
    ("POST", "/api/admin/pipeline/refresh"): "admin JWT or machine refresh token",
    ("POST", "/api/llm/briefing/generate"): "admin JWT or machine refresh token",
    ("POST", "/api/llm/briefing/send"): "admin JWT or machine refresh token",
    ("GET", "/api/admin/llm-cost"): "admin-only operational accounting",
    ("GET", "/api/admin/users/modules"): "admin-only RBAC administration",
    ("GET", "/api/admin/users"): "admin-only RBAC administration",
    ("POST", "/api/admin/users"): "admin-only RBAC administration",
    ("PATCH", "/api/admin/users/{username}"): "admin-only RBAC administration",
    ("DELETE", "/api/admin/users/{username}"): "admin-only RBAC administration",
    ("GET", "/api/admin/ajustes-roles"): "admin-only RBAC administration",
    ("PUT", "/api/admin/ajustes-roles"): "admin-only RBAC administration",
    # POS & ERP transactional core (handles cashier authentication & idempotency internally)
    ("POST", "/api/erp/pos/sales"): "pos sales transactional core with idempotency key",
    ("GET", "/api/erp/pos/sales/{id}"): "pos sales query",
    ("GET", "/api/erp/pos/sales"): "pos sales list",
    ("POST", "/api/erp/pos/sales/{id}/void"): "pos sales voiding with audit reason",
    ("GET", "/api/erp/pos/sessions/current"): "pos cashier active session lookup",
    ("POST", "/api/erp/pos/sessions/open"): "pos cashier session open",
    ("POST", "/api/erp/pos/sessions/{id}/close"): "pos cashier session close",
    ("POST", "/api/erp/pos/sessions/{id}/movements"): "pos cashier session cash movement",
    ("GET", "/api/erp/catalog/products/search"): "pos product catalog search",
    ("GET", "/api/erp/pos/products"): "pos product catalog search alias",
    ("GET", "/api/pos/products"): "pos product catalog search alias",
    # DIAN electronic invoicing core (handles user authentication & tenant isolation internally)
    ("GET", "/api/erp/dian/status"): "dian electronic invoicing status list",
    ("GET", "/api/erp/dian/document/{sale_id}"): "dian electronic document query",
    ("POST", "/api/erp/dian/retry/{sale_id}"): "dian transmission retry (admin/gerente)",
    ("POST", "/api/erp/dian/enqueue/{sale_id}"): "dian document enqueue",
}


def route_modules(method: str, route_template: str) -> tuple[str, ...] | None:
    """Return the required modules for an HTTP route template.

    ERP delta-spec routes (slices 2+ of the transactional write change) are
    policy-declared in ``erp.guards.ERP_ROUTE_MODULES`` and merged here, so a
    router mounted later inherits its matrix entry automatically. They live
    outside :data:`ROUTE_MODULES` because that dict is audited 1:1 against
    routes mounted in the production app (tests/test_auth_modules.py).
    """
    key = (method.upper(), route_template)
    modules = ROUTE_MODULES.get(key)
    if modules is not None:
        return modules
    from motoshop_api.erp.guards import ERP_ROUTE_MODULES

    return ERP_ROUTE_MODULES.get(key)


def _route_path(route: object) -> str | None:
    """Read the canonical template exposed by Starlette/FastAPI route objects."""
    for attribute in ("path_format", "path"):
        value = getattr(route, attribute, None)
        if isinstance(value, str) and value:
            return value
    return None


def _with_root_path(root_path: str, route_path: str) -> str:
    if not root_path:
        return route_path
    return f"/{root_path.strip('/')}/{route_path.lstrip('/')}"


def request_route_template(request: Request) -> str:
    """Resolve one canonical route template from an active request.

    ``scope['route']`` is not a stable source across every FastAPI/Starlette
    combination: an included-router dependency can observe the router-local
    template (``/metrics/...``) while the application policy uses the final
    prefixed template (``/api/metrics/...``). Prefer any already-classified
    scope template, then match the concrete request against the application's
    final route table. This also recovers dynamic templates without converting
    concrete IDs into policy keys.
    """
    method = request.method.upper()
    root_path = request.scope.get("root_path", "")
    scope_route_path = _route_path(request.scope.get("route"))

    if scope_route_path:
        candidates = [scope_route_path, _with_root_path(root_path, scope_route_path)]
        if scope_route_path.startswith("/") and not scope_route_path.startswith("/api/"):
            candidates.append(f"/api{scope_route_path}")
        for candidate in candidates:
            if route_modules(method, candidate) is not None:
                return candidate

    for app_route in getattr(request.app, "routes", ()):
        methods = getattr(app_route, "methods", None)
        if methods and method not in methods:
            continue
        match, _child_scope = app_route.matches(request.scope)
        if match is not Match.FULL:
            continue
        matched_path = _route_path(app_route)
        if matched_path:
            rooted_path = _with_root_path(root_path, matched_path)
            if route_modules(method, rooted_path) is not None:
                return rooted_path
            return matched_path

    concrete_path = request.scope.get("path") or request.url.path
    if route_modules(method, concrete_path) is not None:
        return concrete_path
    return scope_route_path or concrete_path


async def require_route_module(
    request: Request,
    user: User = Depends(get_current_user),
) -> User:
    """Authorize the current request using :data:`ROUTE_MODULES`.

    Missing policy is a server configuration error, not an implicit allow.
    """
    route_template = request_route_template(request)
    modules = route_modules(request.method, route_template)
    if modules is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="La ruta no tiene una política de módulos configurada",
        )
    return authorize_modules(user, modules)
