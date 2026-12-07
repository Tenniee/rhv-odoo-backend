from fastapi import APIRouter

from app.modules.auth.router import router as auth_router
from app.modules.admin.router import router as admin_records_router
from app.modules.analytics.router import router as analytics_router
from app.modules.dashboard.router import router as dashboard_router
from app.modules.catalogue.router import router as catalogue_router
from app.modules.health.router import router as health_router
from app.modules.hr.router import router as hr_router
from app.modules.imports.router import router as imports_router
from app.modules.finance.router import router as finance_router
from app.modules.finance.accounting_router import router as accounting_router
from app.modules.finance.receivables_router import router as receivables_router
from app.modules.inventory.router import router as inventory_router
from app.modules.inventory.requests_router import router as stock_requests_router
from app.modules.organisation.router import router as organisation_router
from app.modules.procurement.router import router as procurement_router
from app.modules.pharmacy.router import router as pharmacy_router
from app.modules.users.router import admin_router, router as users_router
from app.modules.workflows.router import router as workflows_router

api_router = APIRouter()
api_router.include_router(health_router, tags=["Service status"])
api_router.include_router(auth_router, tags=["Sign-in and account"])
api_router.include_router(admin_records_router, tags=["Administration"])
api_router.include_router(analytics_router, tags=["Analytics"])
api_router.include_router(dashboard_router, tags=["Home and tasks"])
api_router.include_router(users_router, tags=["User administration"])
api_router.include_router(admin_router, tags=["User administration"])
api_router.include_router(inventory_router, tags=["Inventory"])
api_router.include_router(stock_requests_router, tags=["Stock requests"])
api_router.include_router(organisation_router, tags=["Organisation and employees"])
api_router.include_router(catalogue_router, tags=["Product catalogue"])
api_router.include_router(finance_router, tags=["Finance"])
api_router.include_router(accounting_router, tags=["Finance accounting"])
api_router.include_router(receivables_router, tags=["Finance receivables and tax"])
api_router.include_router(procurement_router, tags=["Procurement"])
api_router.include_router(pharmacy_router, tags=["Pharmacy"])
api_router.include_router(hr_router, tags=["Human resources and leave"])
api_router.include_router(imports_router, tags=["File uploads"])
api_router.include_router(workflows_router, tags=["Approvals and workflows"])

