"""交易所 API Key/Secret 的静态加密(实盘下单第一阶段)。纯函数,不碰
数据库——和 `security.py` 的密码哈希是同一层级,但**不是同一类问题**。

密码只需要单向校验("这个输入和存的哈希对不对得上"),永远不需要拿回
明文;API Secret 必须能解密回明文才能真的去调交易所的签名端点,所以
这里用**对称加密**(Fernet),不能复用 `security.py::hash_password` 那套
单向哈希——这是这两个模块分开、而不是往 `security.py` 里加两个函数的
唯一原因。
"""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.config import Settings

_INSECURE_CREDENTIAL_ENCRYPTION_KEYS = frozenset(
    {
        "dev-insecure-credential-key-change-me-in-production",  # Settings.credential_encryption_key 自身的字段默认值
    }
)
"""与 `config.py::_INSECURE_JWT_SECRETS` 同一个理由:仓库里公开可见的
占位符,忘了改就等于任何看过这份代码的人都能解密所有用户的交易所
API Secret——密码泄露只能改密码,API Secret 泄露是直接能动用户交易所
账户里的真实资金。
"""


class InsecureCredentialKeyError(ValueError):
    """`credential_encryption_key` 还是占位符——在真正尝试加密/解密任何
    凭据之前拒绝,而不是悄悄用一个公开已知的密钥"加密"出谁都能解开的
    密文。见 `config.py::Settings.credential_encryption_key` 的文档字符串:
    这条校验故意不在应用启动时做,只在真正调用这个模块时触发。
    """


def _derive_fernet_key(raw_key: str) -> bytes:
    """把任意长度的字符串派生成 Fernet 要求的 32 字节 url-safe base64
    密钥——用户只需要提供一个随机字符串(和 `jwt_secret` 同一个心智模型),
    不需要知道 Fernet 对 key 格式本身有什么要求。
    """
    digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _fernet(settings: Settings) -> Fernet:
    if settings.credential_encryption_key in _INSECURE_CREDENTIAL_ENCRYPTION_KEYS:
        raise InsecureCredentialKeyError(
            "CREDENTIAL_ENCRYPTION_KEY 不能是仓库里公开的占位符——"
            "任何人都能看到这个值,拿它就能解密所有用户的交易所 API Secret。"
            "请设置一个真随机的密钥,例如: openssl rand -hex 32"
        )
    return Fernet(_derive_fernet_key(settings.credential_encryption_key))


def encrypt_secret(plaintext: str, settings: Settings) -> str:
    return _fernet(settings).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str, settings: Settings) -> str:
    try:
        return _fernet(settings).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError(
            "凭据解密失败——密文损坏,或 CREDENTIAL_ENCRYPTION_KEY 自加密以来被更换过"
        ) from exc
