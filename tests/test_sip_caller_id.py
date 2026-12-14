"""Outbound caller ID must be the DID RP Digital assigned to the extension the call goes out on."""
from app.core.audio.sip_client import AsteriskSipClient, same_number


def test_same_number_ignores_prefixes():
    assert same_number("+917935486072", "917935486072")
    assert same_number("07935486072", "+91 79354 86072")
    assert not same_number("+919513886363", "+917935486072")
    assert not same_number("", "")


def test_extension_presents_only_its_own_did():
    line = AsteriskSipClient(username="08239", password="x", did_number="+917935486072")
    assert line.can_present("917935486072")
    assert line.can_present(None)
    assert not line.can_present("+919513886363")   # another client's number: RP Digital declines it (603)


def test_extension_line_keeps_its_own_credentials():
    line = AsteriskSipClient(username="09999", password="own-secret", did_number="+919513886363")
    line._reload_env_config()
    assert (line.username, line.password, line.did_number) == ("09999", "own-secret", "+919513886363")
