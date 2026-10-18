"""Preserve each backend's established provider settings for NL baselines."""

def get_langchain_chat_model(model):
    import os
    if os.environ.get('FORMAL_SPEC_BACKEND')=='reinfix':
        from spec.chat_model import get_langchain_chat_model as factory
        return factory(model)
    try:
        from autogpt.llm.chat_model import get_langchain_chat_model as factory
    except ImportError:
        from spec.chat_model import get_langchain_chat_model as factory
    return factory(model)
