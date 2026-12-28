"""One explicit model/provider selection. Never fall back to another paid API."""
from __future__ import annotations

from . import core, provider_gemini, provider_grok, provider_flux


class OpenAI:
    MODELS = core.MODELS
    DEFAULT_MODEL = core.MODELS[0]

    @staticmethod
    def capabilities():
        return {"formats": list(core.OUTPUT_FORMATS), "max_images": core.MAX_IMAGES_PER_CALL,
                "max_references": core.MAX_REFERENCES, "size": "auto or exact WIDTHxHEIGHT",
                "progress": "single new still image", "profiles": True}

    @staticmethod
    def validate(request):
        core.validate(request)


PROVIDERS = {"openai": OpenAI, "gemini": provider_gemini, "grok": provider_grok, "flux": provider_flux}


def provider_for_model(model: str) -> str:
    if not isinstance(model, str):
        raise core.ImageError('model must be text')
    for name, adapter in PROVIDERS.items():
        if model in adapter.MODELS:
            return name
    raise core.ImageError("unknown model; inspect list_models and list_providers")


def default_model(keys: dict[str, str], configured: str | None = None):
    if configured:
        name = provider_for_model(configured)
        if not keys.get(name):
            raise core.ImageError(f"default model requires configured {name} credentials")
        return configured
    for name, adapter in PROVIDERS.items():
        if keys.get(name):
            return adapter.DEFAULT_MODEL
    raise core.ImageError("configure at least one image provider API key")


class Router:
    def __init__(self, keys, model, openai_generate=core.generate):
        self._keys = dict(keys)
        self.default_model = model
        self.openai_generate = openai_generate

    def resolve(self, provider=None, model=None):
        if provider is not None and (not isinstance(provider, str) or provider not in PROVIDERS):
            raise core.ImageError("provider must be openai, gemini, grok or flux")
        if model is not None:
            name = provider_for_model(model)
            if provider is not None and name != provider:
                raise core.ImageError("model does not belong to selected provider")
        elif provider is not None:
            name, model = provider, PROVIDERS[provider].DEFAULT_MODEL
            if provider_for_model(self.default_model) == provider:
                model = self.default_model
        else:
            model = self.default_model
            name = provider_for_model(model)
        if not self._keys.get(name):
            raise core.ImageError(f"provider {name} is not configured")
        return name, model

    def validate(self, request):
        name, model = self.resolve(request.provider, request.model)
        if model != request.model:
            raise core.ImageError("request model must be resolved")
        return PROVIDERS[name].validate(request)

    def generate(self, request):
        self.validate(request)
        name, _ = self.resolve(request.provider, request.model)
        generator = self.openai_generate if name == "openai" else PROVIDERS[name].generate
        return generator(self._keys[name], request)

    def configured(self, name):
        return bool(self._keys.get(name))

    def models(self):
        return [model for name, adapter in PROVIDERS.items() if self._keys.get(name) for model in adapter.MODELS]

    def describe(self):
        providers = {}
        for name, adapter in PROVIDERS.items():
            raw = adapter.capabilities()
            if name == "openai":
                capabilities = {model: {**raw,
                                        "formats": list(core.OUTPUT_FORMATS if model.startswith("gpt-image-2.6") else ("png", "jpeg", "webp")),
                                        "complexity": list(core.COMPLEXITIES) if model.startswith("gpt-image-2.6") else [],
                                        "gif_svg_availability": "requires provider model/account access" if model.startswith("gpt-image-2.6") else "not offered by this adapter",
                                        "gif_local_total_pixel_limit": core.MAX_GIF_TOTAL_PIXELS if model.startswith("gpt-image-2.6") else None}
                                for model in adapter.MODELS}
            else:
                capabilities = raw.get("models", raw)
            providers[name] = {"configured": bool(self._keys.get(name)), "models": list(adapter.MODELS),
                               "default_model": adapter.DEFAULT_MODEL, "capabilities": capabilities}
        return providers
