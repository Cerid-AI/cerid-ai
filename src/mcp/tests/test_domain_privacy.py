# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""utils.domain_privacy: content decides, never source. Messages are ordinary;
the one lock left is key_pii, opened only by a consumer's own grant."""
from __future__ import annotations

from unittest.mock import patch

from utils.domain_privacy import is_domain_visible, visible_domains


def test_none_passes_through():
    assert visible_domains(None) is None


def test_empty_list_returns_empty():
    assert visible_domains([]) == []


def test_messages_and_mail_are_ordinary():
    with patch("core.utils.tracing.get_client_id", return_value="gui"):
        assert visible_domains(["personal", "messages", "imessage", "inbox", "calendar"]) == [
            "personal", "messages", "imessage", "inbox", "calendar",
        ]
        assert is_domain_visible("messages") is True


def test_key_pii_is_hidden_without_its_grant():
    with patch("core.utils.tracing.get_client_id", return_value="gui"):
        assert visible_domains(["general", "key_pii", "KEY PII"]) == ["general"]
        assert is_domain_visible("key_pii") is False


def test_does_not_mutate_input():
    original = ["general", "key_pii"]
    with patch("core.utils.tracing.get_client_id", return_value="gui"):
        visible_domains(original)
    assert original == ["general", "key_pii"]


def test_the_retired_toggle_is_gone():
    import config.settings
    import utils.domain_privacy as dp

    assert not hasattr(config.settings, "SENSITIVE_DOMAIN_RETRIEVAL_ENABLED")
    assert not hasattr(dp, "SENSITIVE_DOMAINS")
    assert not hasattr(dp, "sensitive_domains_opted_in")
