"""Globus failures name the command that actually fixes them."""
from gpu_power_monitor import globus_push as g


def test_cli_suggested_session_update_is_echoed_with_prefix(monkeypatch):
    monkeypatch.setenv("PAI_GLOBUS_CLI_PREFIX", "sudo -u pai -H")
    stderr = ("The resource you are trying to access requires you to re-authenticate.\n"
              "Please run:\n\n  globus session update globus.rc.fas.harvard.edu\n\nto re-authenticate.")
    kind, message = g.explain_cli_error(stderr)
    assert kind == "session"
    assert "sudo -u pai -H globus session update globus.rc.fas.harvard.edu --no-local-server" in message
    assert "globus login" not in message


def test_session_requirement_without_a_suggested_line(monkeypatch):
    monkeypatch.delenv("PAI_GLOBUS_CLI_PREFIX", raising=False)
    kind, message = g.explain_cli_error("AuthenticationRequired: session_required_single_domain")
    assert kind == "session"
    assert message.endswith("globus session update globus.rc.fas.harvard.edu --no-local-server")


def test_consent_line_is_echoed(monkeypatch):
    monkeypatch.delenv("PAI_GLOBUS_CLI_PREFIX", raising=False)
    stderr = "ConsentRequired\nPlease run:\n  globus session consent 'urn:globus:auth:scope:transfer.api.globus.org:all[*x]'\n"
    kind, message = g.explain_cli_error(stderr)
    assert kind == "consent"
    assert "globus session consent 'urn:globus:auth:scope:transfer.api.globus.org:all[*x]' --no-local-server" in message


def test_no_credentials_suggests_login_then_session(monkeypatch):
    monkeypatch.delenv("PAI_GLOBUS_CLI_PREFIX", raising=False)
    kind, message = g.explain_cli_error("MissingLoginError: Missing login for auth.globus.org, please run\n  globus login")
    assert kind == "login"
    assert "globus login --no-local-server" in message and "session update" in message


def test_unrelated_errors_are_not_auth(monkeypatch):
    assert g.explain_cli_error("Endpoint not found") is None


def test_run_globus_raises_typed_error(monkeypatch):
    import subprocess

    class Proc:
        returncode = 1
        stdout = ""
        stderr = "Please run:\n  globus session update globus.rc.fas.harvard.edu\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Proc())
    try:
        g._run_globus(["ls", "x"])
    except g.GlobusUnavailable as exc:
        assert exc.kind == "session"
        assert "session update" in str(exc)
    else:
        raise AssertionError("expected GlobusUnavailable")
