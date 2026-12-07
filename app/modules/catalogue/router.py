from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_has_permission
from app.core.pagination import Page
from app.db.session import get_db_session
from app.modules.catalogue.schema import (CategoryCreate, CategoryPatch, ConversionCreate,
    LocationPolicy, ProductCreate, ProductPatch, SupplierCreate, SupplierPatch, SupplierQuote, UnitCreate)

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def require(session: AsyncSession, user: CurrentUser, code: str) -> None:
    if not await user_has_permission(session, user.id, code):
        raise HTTPException(status_code=403, detail="You are not allowed to do that.")


def conflict(exc: IntegrityError, message: str) -> HTTPException:
    """A duplicate gets a plain 409; a pointer to something that does not exist gets a 422."""
    code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None) or ""
    if code == "23503" or "foreign key" in str(exc.orig).lower():
        return HTTPException(status_code=422, detail="One of the chosen options no longer exists. Please refresh the page and try again.")
    return HTTPException(status_code=409, detail=message)


async def list_rows(session: AsyncSession, sql: str, params: dict):
    result = await session.execute(text(sql), params)
    return [dict(row) for row in result.mappings()]


def patch_sql(payload, table: str, allowed: set[str], record_id: UUID, session: AsyncSession):
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Choose at least one detail to update.")
    if not set(changes) <= allowed:
        raise HTTPException(status_code=422, detail="One or more fields cannot be changed here.")
    assignments = ",".join(f"{key}=:{key}" for key in changes)
    if table in {"product", "supplier"}:
        assignments += ",updated_at=now()" if table == "product" else ""
    changes["id"] = record_id
    return text(f"UPDATE rhv.{table} SET {assignments} WHERE id=:id RETURNING *"), changes


@router.get("/products", summary="Search active products")
async def products(user: SignedInUser, session: DbSession, q: str | None = None,
    category_id: UUID | None = None, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    await require(session,user,"catalogue.read"); Page(limit,offset).validate()
    rows = await list_rows(session,"""SELECT p.id,p.sku,p.name,p.description,p.category_id,c.name AS category_name,p.base_unit_id,u.code AS unit_code,p.is_stockable,p.batch_tracking,p.is_active
        FROM rhv.product p LEFT JOIN rhv.product_category c ON c.id=p.category_id JOIN rhv.unit_of_measure u ON u.id=p.base_unit_id
        WHERE p.is_active
            AND (
                CAST(:q AS text) IS NULL
                OR p.name ILIKE '%' || CAST(:q AS text) || '%'
                OR p.sku ILIKE '%' || CAST(:q AS text) || '%'
            )
            AND (
                CAST(:category AS uuid) IS NULL
                OR p.category_id = CAST(:category AS uuid)
            )
        ORDER BY p.name LIMIT :limit OFFSET :offset""",{"q":q.strip() if q else None,"category":category_id,"limit":limit,"offset":offset})
    return {"items":rows,"limit":limit,"offset":offset}


@router.post("/products", status_code=201, summary="Add a product")
async def create_product(payload: ProductCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("""INSERT INTO rhv.product(sku,name,description,category_id,base_unit_id,is_stockable,batch_tracking)
            VALUES (:sku,:name,:description,:category_id,:base_unit_id,:is_stockable,:batch_tracking) RETURNING *"""),payload.model_dump())).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"An item with this item code already exists. Please use a different code.") from exc
    await session.commit();return dict(row)


@router.get("/products/{product_id}", summary="View product details")
async def get_product(product_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    row=(await session.execute(text("""SELECT p.*,c.name AS category_name,u.code AS base_unit_code FROM rhv.product p
        LEFT JOIN rhv.product_category c ON c.id=p.category_id JOIN rhv.unit_of_measure u ON u.id=p.base_unit_id WHERE p.id=:id"""),{"id":product_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Product was not found.")
    return dict(row)


@router.patch("/products/{product_id}", summary="Edit product details")
async def patch_product(product_id:UUID,payload:ProductPatch,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    stmt,params=patch_sql(payload,"product",{"sku","name","description","category_id","base_unit_id","is_stockable","batch_tracking","is_active"},product_id,session)
    try:
        row=(await session.execute(stmt,params)).mappings().first()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"Another item already uses this item code.") from exc
    if not row:raise HTTPException(status_code=404,detail="Product was not found.")
    await session.commit();return dict(row)


@router.get("/product-categories", summary="List product categories")
async def categories(user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    return {"items":await list_rows(session,"SELECT id,name,parent_id,is_active FROM rhv.product_category ORDER BY name",{})}


@router.post("/product-categories",status_code=201,summary="Add a product category")
async def create_category(payload:CategoryCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("INSERT INTO rhv.product_category(name,parent_id) VALUES (:name,:parent_id) RETURNING *"),payload.model_dump())).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"A category with this name already exists. Please choose a different name.") from exc
    await session.commit();return dict(row)


@router.patch("/product-categories/{category_id}",summary="Edit a product category")
async def patch_category(category_id:UUID,payload:CategoryPatch,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    if payload.parent_id==category_id:raise HTTPException(status_code=422,detail="A category cannot be its own parent.")
    stmt,params=patch_sql(payload,"product_category",{"name","parent_id","is_active"},category_id,session)
    try:
        row=(await session.execute(stmt,params)).mappings().first()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"A category with this name already exists.") from exc
    if not row:raise HTTPException(status_code=404,detail="Category was not found.")
    await session.commit();return dict(row)


@router.get("/units",summary="List units of measure")
async def units(user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    return {"items":await list_rows(session,"SELECT id,code,name,dimension FROM rhv.unit_of_measure ORDER BY name",{})}


@router.post("/units",status_code=201,summary="Add a unit of measure")
async def create_unit(payload:UnitCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("INSERT INTO rhv.unit_of_measure(code,name,dimension) VALUES (:code,:name,:dimension) RETURNING *"),payload.model_dump())).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"A unit with this short form already exists. Please choose a different one.") from exc
    await session.commit();return dict(row)


@router.get("/products/{product_id}/unit-conversions",summary="View permitted unit conversions")
async def conversions(product_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    return {"items":await list_rows(session,"""SELECT c.id,c.product_id,c.factor,f.id AS from_unit_id,f.code AS from_unit,t.id AS to_unit_id,t.code AS to_unit
        FROM rhv.product_unit_conversion c JOIN rhv.unit_of_measure f ON f.id=c.from_unit_id JOIN rhv.unit_of_measure t ON t.id=c.to_unit_id
        WHERE c.product_id=:product ORDER BY f.code,t.code""",{"product":product_id})}


@router.post("/products/{product_id}/unit-conversions",status_code=201,summary="Configure a unit conversion")
async def create_conversion(product_id:UUID,payload:ConversionCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("""INSERT INTO rhv.product_unit_conversion(product_id,from_unit_id,to_unit_id,factor)
            VALUES (:product,:from_unit,:to_unit,:factor) RETURNING *"""),{"product":product_id,"from_unit":payload.from_unit_id,"to_unit":payload.to_unit_id,"factor":payload.factor})).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"This conversion has already been added for this item.") from exc
    await session.commit();return dict(row)


@router.get("/products/{product_id}/locations",summary="View stocking and reorder rules")
async def product_locations(product_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    return {"items":await list_rows(session,"""SELECT pol.location_id,l.code,l.name,pol.reorder_point,pol.reorder_quantity
        FROM rhv.product_location_policy pol JOIN rhv.storage_location l ON l.id=pol.location_id WHERE pol.product_id=:product ORDER BY l.name""",{"product":product_id})}


@router.put("/products/{product_id}/locations/{location_id}/policy",summary="Set reorder policy")
async def set_location_policy(product_id:UUID,location_id:UUID,payload:LocationPolicy,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("""INSERT INTO rhv.product_location_policy(product_id,location_id,reorder_point,reorder_quantity)
            VALUES (:product,:location,:point,:quantity) ON CONFLICT(product_id,location_id) DO UPDATE SET reorder_point=EXCLUDED.reorder_point,reorder_quantity=EXCLUDED.reorder_quantity
            RETURNING product_id,location_id,reorder_point,reorder_quantity"""),{"product":product_id,"location":location_id,"point":payload.reorder_point,"quantity":payload.reorder_quantity})).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"This rule could not be saved.") from exc
    await session.commit();return dict(row)


@router.get("/suppliers",summary="Search internal suppliers")
async def suppliers(user:SignedInUser,session:DbSession,q:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"catalogue.read");Page(limit,offset).validate()
    rows=await list_rows(session,"""SELECT id,code,name,tax_id,email,phone,is_active FROM rhv.supplier WHERE (
    CAST(:q AS text) IS NULL
    OR name ILIKE '%' || CAST(:q AS text) || '%'
    OR code ILIKE '%' || CAST(:q AS text) || '%'
    ) ORDER BY name LIMIT :limit OFFSET :offset""",{"q":q.strip() if q else None,"limit":limit,"offset":offset})
    return {"items":rows,"limit":limit,"offset":offset}


@router.post("/suppliers",status_code=201,summary="Add an internal supplier")
async def create_supplier(payload:SupplierCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("""INSERT INTO rhv.supplier(code,name,tax_id,email,phone,address) VALUES (:code,:name,:tax_id,:email,:phone,:address) RETURNING *"""),payload.model_dump())).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"A supplier with this name already exists. Please choose a different name.") from exc
    await session.commit();return dict(row)


@router.get("/suppliers/{supplier_id}",summary="View supplier details")
async def get_supplier(supplier_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    row=(await session.execute(text("SELECT id,code,name,tax_id,email,phone,address,is_active,created_at FROM rhv.supplier WHERE id=:id"),{"id":supplier_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Supplier was not found.")
    return dict(row)


@router.patch("/suppliers/{supplier_id}",summary="Update supplier details")
async def patch_supplier(supplier_id:UUID,payload:SupplierPatch,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    stmt,params=patch_sql(payload,"supplier",{"name","tax_id","email","phone","address","is_active"},supplier_id,session)
    try:
        row=(await session.execute(stmt,params)).mappings().first()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"Another supplier already has this name or tax number.") from exc
    if not row:raise HTTPException(status_code=404,detail="Supplier was not found.")
    await session.commit();return dict(row)


@router.get("/products/{product_id}/suppliers",summary="View supplier quotes for a product")
async def product_suppliers(product_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.read")
    if not await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.product WHERE id=:id)"),{"id":product_id}):
        raise HTTPException(status_code=404,detail="Product was not found.")
    return {"items":await list_rows(session,"""SELECT ps.supplier_id,s.code,s.name AS supplier_name,ps.supplier_product_ref,ps.quoted_unit_price,ps.quoted_at
        FROM rhv.product_supplier ps JOIN rhv.supplier s ON s.id=ps.supplier_id WHERE ps.product_id=:product ORDER BY s.name""",{"product":product_id})}


@router.put("/products/{product_id}/suppliers/{supplier_id}",summary="Set a supplier's quoted product price")
async def upsert_product_supplier(product_id:UUID,supplier_id:UUID,payload:SupplierQuote,user:SignedInUser,session:DbSession):
    await require(session,user,"catalogue.manage")
    try:
        row=(await session.execute(text("""INSERT INTO rhv.product_supplier(product_id,supplier_id,supplier_product_ref,quoted_unit_price,quoted_at)
            VALUES (:product,:supplier,:ref,:price,CASE WHEN :price IS NULL THEN NULL ELSE now() END)
            ON CONFLICT(product_id,supplier_id) DO UPDATE SET supplier_product_ref=EXCLUDED.supplier_product_ref,quoted_unit_price=EXCLUDED.quoted_unit_price,quoted_at=EXCLUDED.quoted_at
            RETURNING *"""),{"product":product_id,"supplier":supplier_id,"ref":payload.supplier_product_ref,"price":payload.quoted_unit_price})).mappings().one()
    except IntegrityError as exc:
        await session.rollback();raise conflict(exc,"This price could not be saved.") from exc
    await session.commit();return dict(row)
