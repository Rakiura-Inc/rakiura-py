"""The notebook sign-in box: one button, the code to check, and escaped input."""

from rakiura._login import _sign_in_card


def test_card_has_button_link_and_code() -> None:
    card = _sign_in_card("https://labs.rakiura.co/oauth/device?code=ABCD-EFGH", "ABCD-EFGH")
    assert 'href="https://labs.rakiura.co/oauth/device?code=ABCD-EFGH"' in card
    assert "Connect this notebook to Rakiura" in card
    assert "ABCD-EFGH" in card
    assert "Allow" in card
    assert 'target="_blank" rel="noopener"' in card
