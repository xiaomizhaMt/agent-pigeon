import hashlib
import hmac


class Sha256LeaseDigests:
    def matches(self, secret: bytes, expected: str) -> bool:
        return len(secret) == 32 and hmac.compare_digest(
            hashlib.sha256(secret).hexdigest(), expected
        )
