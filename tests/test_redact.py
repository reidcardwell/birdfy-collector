import io
import logging

from birdfy_collector import redact


def test_redacts_registered_values_and_query_strings():
    redact.register("hunter2-secret")
    out = redact.redact("pw hunter2-secret at https://example.com/p.jpg?X-Amz-Signature=abc123&x=1 ok")
    assert "hunter2-secret" not in out
    assert "X-Amz-Signature" not in out and "abc123" not in out
    assert "https://example.com/p.jpg" in out and out.endswith("ok")


def test_empty_value_is_ignored():
    redact.register("")
    assert redact.redact("plain text") == "plain text"


def test_logging_redacts_traceback_with_password_and_signed_link():
    redact.register("pa55word-xyz")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(redact.RedactingFormatter("%(levelname)s %(message)s"))
    log = logging.getLogger("test-redact")
    log.handlers[:] = [handler]
    log.propagate = False
    try:
        raise RuntimeError("login failed for pa55word-xyz at https://example.com/a.jpg?X-Amz-Signature=sig999")
    except RuntimeError:
        log.exception("boom")
    text = stream.getvalue()
    assert "Traceback" in text and "boom" in text
    assert "pa55word-xyz" not in text and "sig999" not in text


def test_setup_logging_installs_redacting_handler(capsys):
    redact.register("s3cret-value")
    redact.setup_logging("warning")
    logging.getLogger("x").warning("token s3cret-value https://example.com/p?sig=zzz")
    err = capsys.readouterr().err
    assert "s3cret-value" not in err and "sig=zzz" not in err
    assert "WARNING" in err
