from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError

# Argon2id with recommended OWASP-aligned parameters; constant-time verification
# is handled internally by argon2-cffi.
_password_hasher = PasswordHash.recommended()


def hash_password(plain: str) -> str:
    """Hash a plaintext password using Argon2id."""
    if not plain:
        raise ValueError("Password cannot be empty.")
    return _password_hasher.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash."""
    if not plain or not hashed:
        return False
    try:
        return _password_hasher.verify(plain, hashed)
    except (UnknownHashError, ValueError):
        return False
