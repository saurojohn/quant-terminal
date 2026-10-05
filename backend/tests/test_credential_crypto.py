"""交易所 API Key/Secret 静态加密(实盘下单 Phase 1)。

纯函数,不需要数据库——但仍然要真的加密+解密一遍验证往返正确,不只是
断言"没有抛异常"。
"""

import pytest

from app.auth.credential_crypto import (
    InsecureCredentialKeyError,
    decrypt_secret,
    encrypt_secret,
)
from app.config import Settings


def _settings(key: str = "a-real-random-test-key-not-the-placeholder") -> Settings:
    return Settings(credential_encryption_key=key)


class TestRoundTrip:
    def test_encrypts_and_decrypts_back_to_the_original_plaintext(self) -> None:
        settings = _settings()
        ciphertext = encrypt_secret("super-secret-api-key-12345", settings)
        assert ciphertext != "super-secret-api-key-12345", "密文不该看起来还是明文"
        assert decrypt_secret(ciphertext, settings) == "super-secret-api-key-12345"

    def test_same_plaintext_encrypted_twice_produces_different_ciphertext(self) -> None:
        """Fernet 每次加密都带一个随机 IV——同一段明文加密两次应该长得
        不一样,否则密文本身会泄露"两个用户用了同一把 API Key"这类信息。
        """
        settings = _settings()
        first = encrypt_secret("same-secret", settings)
        second = encrypt_secret("same-secret", settings)
        assert first != second
        assert decrypt_secret(first, settings) == "same-secret"
        assert decrypt_secret(second, settings) == "same-secret"

    def test_decrypting_with_a_different_key_fails_loudly(self) -> None:
        ciphertext = encrypt_secret("secret", _settings("key-one-not-a-placeholder"))
        with pytest.raises(ValueError, match="解密失败"):
            decrypt_secret(ciphertext, _settings("key-two-not-a-placeholder"))


class TestInsecureKeyRejection:
    def test_encrypt_refuses_the_known_placeholder(self) -> None:
        placeholder_settings = _settings("dev-insecure-credential-key-change-me-in-production")
        with pytest.raises(InsecureCredentialKeyError):
            encrypt_secret("anything", placeholder_settings)

    def test_decrypt_refuses_the_known_placeholder_too(self) -> None:
        placeholder_settings = _settings("dev-insecure-credential-key-change-me-in-production")
        with pytest.raises(InsecureCredentialKeyError):
            decrypt_secret("irrelevant-ciphertext", placeholder_settings)

    def test_the_actual_field_default_is_the_placeholder(self) -> None:
        """`Settings.credential_encryption_key` 的字段默认值必须和这里
        拒绝的占位符字符串完全一致——否则真的忘了配置这个环境变量的部署
        会悄悄用一个"不在拒绝名单里"的默认值加密,校验形同虚设。
        """
        assert Settings().credential_encryption_key == "dev-insecure-credential-key-change-me-in-production"


class TestDecryptionErrorType:
    """解密失败要有自己的类型,不能是裸 `ValueError`。

    上层把 `ValueError` 统一映射成 404「账户不存在」,而这两件事性质完全
    不同:账户不存在是客户端问题;解密失败是**服务端配置问题**,而且不是
    某一个账户的问题——密钥被换掉意味着所有实盘账户的凭据都解不开了。
    """

    def test_it_is_a_distinct_type(self) -> None:
        from app.auth.credential_crypto import CredentialDecryptionError, decrypt_secret

        settings = Settings(credential_encryption_key="a-real-key-not-the-placeholder")
        with pytest.raises(CredentialDecryptionError):
            decrypt_secret("not-a-valid-fernet-token", settings)

    def test_it_still_subclasses_value_error(self) -> None:
        """既有的 `except ValueError` 调用点不能因为这次收窄而漏接。"""
        from app.auth.credential_crypto import CredentialDecryptionError

        assert issubclass(CredentialDecryptionError, ValueError)

    def test_a_rotated_key_produces_it_too(self) -> None:
        """最真实的触发场景:密文没坏,是密钥换了。"""
        from app.auth.credential_crypto import (
            CredentialDecryptionError,
            decrypt_secret,
            encrypt_secret,
        )

        old = Settings(credential_encryption_key="key-used-when-encrypting")
        new = Settings(credential_encryption_key="a-different-key-set-later")
        ciphertext = encrypt_secret("my-api-secret", old)

        with pytest.raises(CredentialDecryptionError, match="重新录入"):
            decrypt_secret(ciphertext, new)
