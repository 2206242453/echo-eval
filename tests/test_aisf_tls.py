"""Offline TLS selection and error reporting. No gateway credentials required."""
import ssl
from unittest.mock import Mock

import pytest

from echo_eval.aisf import transport


@pytest.fixture
def pem_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("AISF_TLS_KEY_PASSWORD", raising=False)
    for name in ("ca.pem", "tls.pem", "tls.key"):
        (tmp_path / name).touch()
    return tmp_path


@pytest.fixture
def client(monkeypatch):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(context, "load_cert_chain", Mock())
    monkeypatch.setattr(ssl, "create_default_context", Mock(return_value=context))
    return context


def test_pem_preferred_with_hostname_and_ca_verification(pem_dir, client, monkeypatch):
    (pem_dir / "ca.crt").touch()
    (pem_dir / "tls.p12").touch()
    monkeypatch.setattr(transport, "load_p12", Mock())
    assert transport.uses_pem(pem_dir)
    assert transport.tls_context(pem_dir, None) is client
    ssl.create_default_context.assert_called_once_with(cafile=str(pem_dir / "ca.pem"))
    transport.load_p12.assert_not_called()
    assert client.check_hostname and client.verify_mode == ssl.CERT_REQUIRED
    assert client.minimum_version == ssl.TLSVersion.TLSv1_3
    assert client.load_cert_chain.call_args.args == (pem_dir / "tls.pem", pem_dir / "tls.key")
    assert callable(client.load_cert_chain.call_args.kwargs["password"])


@pytest.mark.parametrize("missing", ["ca.pem", "tls.pem", "tls.key"])
def test_incomplete_pem_never_uses_p12(pem_dir, client, missing):
    (pem_dir / missing).unlink()
    (pem_dir / "ca.crt").touch()
    (pem_dir / "tls.p12").touch()
    with pytest.raises(transport.TLSConfigError, match=missing):
        transport.tls_context(pem_dir, None)
    ssl.create_default_context.assert_not_called()


def test_encrypted_key_uses_env_then_file_and_never_prompts(pem_dir, client, monkeypatch):
    client.load_cert_chain.side_effect = lambda *args, password: password()
    with pytest.raises(transport.TLSConfigError, match="AISF_TLS_KEY_PASSWORD"):
        transport.tls_context(pem_dir, None)
    (pem_dir / "tls-key.pwd").write_text("from-file\n", encoding="utf-8-sig")
    transport.tls_context(pem_dir, None)
    assert client.load_cert_chain.call_args.kwargs["password"]() == "from-file"
    monkeypatch.setenv("AISF_TLS_KEY_PASSWORD", "from-env")
    transport.tls_context(pem_dir, None)
    assert client.load_cert_chain.call_args.kwargs["password"]() == "from-env"


@pytest.mark.parametrize("bad_ca", [True, False])
def test_tls_load_errors_redact_underlying_messages(pem_dir, client, bad_ca):
    failing = ssl.create_default_context if bad_ca else client.load_cert_chain
    failing.side_effect = ssl.SSLError("sensitive")
    with pytest.raises(transport.TLSConfigError, match="ca.pem" if bad_ca else "tls.key") as err:
        transport.tls_context(pem_dir, None)
    assert "sensitive" not in str(err.value)


def test_legacy_p12_and_pin_still_require_ca_verification(tmp_path, client, monkeypatch):
    monkeypatch.setattr(transport, "load_p12", Mock())
    assert not transport.uses_pem(tmp_path)
    transport.tls_context(tmp_path, b"pin")
    ssl.create_default_context.assert_called_once_with(cafile=str(tmp_path / "ca.crt"))
    transport.load_p12.assert_called_once_with(client, tmp_path)
    assert not client.check_hostname and client.verify_mode == ssl.CERT_REQUIRED
    client.load_cert_chain.assert_not_called()
