from app.models.account import Account
from app.repositories.base import ScopedRepository


class AccountRepository(ScopedRepository[Account]):
    model = Account
