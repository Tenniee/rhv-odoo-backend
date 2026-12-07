import asyncio
from getpass import getpass

from sqlalchemy import text

from app.core.security import hash_password
from app.db.session import dispose_engine, get_engine


async def bootstrap_admin() -> None:
    username = input("Administrator username: ").strip()
    email = input("Administrator email (optional): ").strip() or None
    password = getpass("Administrator password (at least 12 characters): ")
    if len(password) < 12:
        raise SystemExit("Password must be at least 12 characters.")

    engine = get_engine()
    async with engine.begin() as connection:
        existing = await connection.execute(text("SELECT EXISTS(SELECT 1 FROM rhv.user_account)"))
        if existing.scalar_one():
            raise SystemExit("Bootstrap is only available before the first user account exists.")

        role_id = (
            await connection.execute(
                text("""
                    INSERT INTO rhv.role(name,description)
                    VALUES ('System Administrator','Initial system administrator role')
                    ON CONFLICT(name) DO UPDATE SET name=EXCLUDED.name
                    RETURNING id
                """)
            )
        ).scalar_one()
        permission_ids = (
            await connection.execute(
                text("SELECT id FROM rhv.permission WHERE code = ANY(ARRAY['users.password_reset','users.read','users.create','users.update','users.roles.manage','roles.read','roles.manage','delegations.manage'])")
            )
        ).scalars().all()
        user_id = (
            await connection.execute(
                text("""
                    INSERT INTO rhv.user_account(username,email,password_hash)
                    VALUES (:username,:email,:password_hash)
                    RETURNING id
                """),
                {"username": username, "email": email, "password_hash": hash_password(password)},
            )
        ).scalar_one()
        for permission_id in permission_ids:
            await connection.execute(
                text("INSERT INTO rhv.role_permission(role_id,permission_id) VALUES (:role,:permission) ON CONFLICT DO NOTHING"),
                {"role": role_id, "permission": permission_id},
            )
        await connection.execute(
            text("INSERT INTO rhv.user_role_assignment(user_id,role_id) VALUES (:user,:role)"),
            {"user": user_id, "role": role_id},
        )
    print(f"Created initial administrator account: {username}")


if __name__ == "__main__":
    try:
        asyncio.run(bootstrap_admin())
    finally:
        asyncio.run(dispose_engine())

