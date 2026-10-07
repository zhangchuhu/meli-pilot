"""Bounded garment fact codes rendered through local templates, without API clients."""
import re
try:
    from . import prompt_builder
except ImportError:
    import prompt_builder

class GarmentFactError(ValueError):
    pass

_SAFE_FACT_CODE = re.compile(r"[a-z][a-z0-9_-]{0,47}:[a-z0-9][a-z0-9_-]{0,79}\Z")
_MAX_GARMENT_FACTS = 64

_FACT_LABELS = {
    "garment_type": "Garment type evidence",
    "sleeves": "Sleeve construction evidence",
    "neckline": "Neckline evidence",
    "closure": "Closure evidence",
    "silhouette": "Silhouette evidence",
    "material": "Material-family evidence",
    "color": "Color-family evidence",
    "collar_shape": "Collar-shape evidence",
    "collar_size": "Collar-size evidence",
    "placket": "Placket evidence",
    "closure_type": "Closure-type evidence",
    "closure_state": "Closure-state evidence",
    "sleeve_length": "Sleeve-length evidence",
    "sleeve_coverage": "Sleeve-coverage evidence",
    "cuff": "Cuff evidence",
    "front_style": "Front-style evidence",
    "undergarment_visibility": "Undergarment-visibility evidence",
    "trim": "Trim evidence",
}
_REQUIRED_FACT_TEMPLATES = {
    "color:ivory": "Use the evidenced ivory color.",
    "material:lace": "Preserve the evidenced lace material.",
    "trim:lace": "Preserve the evidenced lace trim and edge details.",
    "closure_state:closed": "Keep the evidenced closure closed.",
    "cuff:present": "Preserve both evidenced cuffs.",
}
_FORBIDDEN_FACT_TEMPLATES = {
    "neckline:v-neck": "Use no V-neck construction.",
    "front_style:open-cardigan": "Use no open-cardigan front.",
    "undergarment_visibility:exposed-straps":
        "Show no exposed undergarment straps.",
}


def render_garment_facts(
        required: tuple[str, ...], forbidden: tuple[str, ...],
) -> prompt_builder.GarmentFacts:
    codes = required + forbidden
    if (not codes or len(codes) > _MAX_GARMENT_FACTS
            or any(_SAFE_FACT_CODE.fullmatch(code) is None for code in codes)
            or len(set(codes)) != len(codes)):
        raise GarmentFactError(
            "garment facts are not safe category:value codes",
        )

    def label(category: str) -> str:
        return _FACT_LABELS.get(
            category,
            category.replace("_", " ").replace("-", " ").capitalize()
            + " evidence",
        )

    def readable(value: str) -> str:
        return value.replace("_", " ").replace("-", " ")

    def render_required(values: tuple[str, ...]) -> tuple[str, ...]:
        remaining = list(values)
        rendered: list[str] = []

        def composite(parts: tuple[str, ...], sentence: str) -> None:
            if all(part in remaining for part in parts):
                rendered.append(sentence)
                for part in parts:
                    remaining.remove(part)

        composite(
            ("collar_shape:pointed", "collar_size:small"),
            "Preserve the evidenced small pointed collar.",
        )
        composite(
            (
                "placket:continuous-to-bottom", "closure_type:pearl-buttons",
                "closure_state:closed",
            ),
            "Preserve the continuous button placket with pearl buttons, closed through the bottom.",
        )
        composite(
            ("sleeve_length:long", "sleeve_coverage:both", "cuff:present"),
            "Preserve both long sleeves and both cuffs.",
        )
        for code in remaining:
            category, value = code.split(":", 1)
            rendered.append(
                _REQUIRED_FACT_TEMPLATES.get(
                    code, f"{label(category)}: {readable(value)}.",
                )
            )
        return tuple(rendered)

    def render_forbidden(values: tuple[str, ...]) -> tuple[str, ...]:
        rendered: list[str] = []
        for code in values:
            category, value = code.split(":", 1)
            rendered.append(
                _FORBIDDEN_FACT_TEMPLATES.get(
                    code,
                    f"Do not use {label(category).lower()}: {readable(value)}.",
                )
            )
        return tuple(rendered)

    return prompt_builder.GarmentFacts(
        required=render_required(required), forbidden=render_forbidden(forbidden),
    )


