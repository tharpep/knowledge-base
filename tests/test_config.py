from core.config import AppConfig


def test_default_model_is_haiku_5_5():
    """The model id the knowledge base sends to the gateway by default."""
    assert AppConfig.model_fields["default_model"].default == "claude-haiku-5-5"
