from zoneinfo import ZoneInfo

from django import template
from django.utils import timezone

register = template.Library()
IST = ZoneInfo("Asia/Kolkata")

_ROLE_LABELS = {
    "cpu": "Processor (CPU)",
    "motherboard": "Motherboard",
    "ram": "Memory (RAM)",
    "storage": "Storage (SSD)",
    "psu": "Power Supply (PSU)",
    "case": "Chassis / Case",
    "gpu": "Graphics (GPU)",
    "cooling": "Cooling",
    "monitor": "Monitor (Optional)",
    "peripheral": "Peripheral (Optional)",
}

_COVERAGE_LABELS = {
    "bios": "BIOS / Microcode",
    "memory": "Memory (QVL / Speed)",
    "storage": "Storage (M.2 / SATA)",
    "physical": "Physical Clearances",
    "thermal": "Thermal / Cooling",
    "power": "Power Headroom",
    "graphics": "Display / Graphics",
}


@register.filter
def ist(value):
    if not value:
        return "—"
    return timezone.localtime(value, IST).strftime("%d %b %Y %H:%M:%S")


@register.filter
def inr(paise):
    if paise in (None, ""):
        return "—"
    return "₹{:,.2f}".format(int(paise) / 100)


@register.filter
def duration(seconds):
    seconds = int(seconds)
    if seconds % 3600 == 0:
        return "%d h" % (seconds // 3600)
    return "%d s" % seconds


@register.filter
def role_label(role):
    return _ROLE_LABELS.get(str(role or "").lower(), str(role or "").replace("_", " ").title())


@register.filter
def coverage_label(area):
    return _COVERAGE_LABELS.get(str(area or "").lower(), str(area or "").replace("_", " ").title())


@register.filter
def human_reason(code):
    """Translate optimizer rejection codes into clear, privacy-safe retailer labels
    (never exposing private wholesale or margin numbers)."""
    raw = str(code or "")
    if raw.startswith("ram_below_minimum:"):
        detail = raw.split(":", 1)[1]
        if "<" in detail:
            have, need = detail.split("<", 1)
            return f"RAM below minimum ({have} GB < {need} GB)"
        return f"RAM below minimum ({detail})"
    if raw.startswith("storage_below_minimum:"):
        detail = raw.split(":", 1)[1]
        if "<" in detail:
            have, need = detail.split("<", 1)
            return f"Storage below minimum ({have} GB < {need} GB)"
        return f"Storage below minimum ({detail})"
    if raw.startswith("over_budget:"):
        detail = raw.split(":", 1)[1]
        if ">" in detail:
            measured, cap = detail.split(">", 1)
            if measured.isdigit() and cap.isdigit():
                return f"Over budget ({inr(int(measured))} > {inr(int(cap))})"
        return "Over budget"
    if raw == "merchandise_margin_below_policy":
        return "Merchandise margin below policy floor"
    if raw == "combined_margin_below_policy":
        return "Delivered margin below policy floor"
    if raw.startswith("out_of_stock:"):
        return "Insufficient stock (%s)" % raw.split(":", 1)[1]
    if raw.startswith("product_inactive:"):
        return "Product inactive (%s)" % raw.split(":", 1)[1]
    if raw.startswith("role_change_not_permitted:"):
        return "Role change not permitted (%s)" % raw.split(":", 1)[1]
    if raw.startswith("missing_data:"):
        return "Missing verified data (%s)" % raw.split(":", 1)[1].replace("_", " ")
    return raw.replace("_", " ")


@register.filter
def constraints(value):
    """Render model-supplied constraint hints; labelled as unverified hints."""
    if not value:
        return ""
    parts = []
    for key, val in value.items():
        if key == "_source":
            continue
        if key == "budget_paise":
            val = inr(val)
        parts.append("%s: %s" % (key.replace("_", " "), val))
    label = " (agent hint, unverified)" if value.get("_source") else ""
    return "; ".join(parts) + label
