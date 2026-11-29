import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import rbac  # noqa: E402
from core.auth import register_user  # noqa: E402
from models import Role, UserRole, get_session, init_db  # noqa: E402


def _existing_admins() -> list:
    db = get_session()
    try:
        role = db.query(Role).filter_by(tenant_id=None, name="platform_admin").first()
        if role is None:
            return []
        return [ur.user_id for ur in db.query(UserRole).filter_by(role_id=role.id).all()]
    finally:
        db.close()


def main() -> int:
    init_db()
    existing = _existing_admins()
    if existing and "--another" not in sys.argv:
        print(f"A platform administrator already exists ({len(existing)} account(s)); nothing created. "
              "Run with --another to add one more.")
        return 0
    username = input("Platform admin username: ").strip()
    email = input("Email: ").strip()
    password = os.environ.get("DATAPILOT_ADMIN_PASSWORD") or getpass.getpass("Password (min 8 chars): ")
    user = register_user(username, email, password)
    db = get_session()
    try:
        role = db.query(Role).filter_by(tenant_id=None, name="platform_admin").first()
        if role is None:
            role = Role(tenant_id=None, name="platform_admin", permissions_json='["platform:manage"]', clearance="public", builtin=True)
            db.add(role)
            db.flush()
        db.add(UserRole(user_id=user.id, role_id=role.id))
        db.commit()
    finally:
        db.close()
    print(f"Platform administrator '{username}' created. Use it only to create banks; it has no access to bank data.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
