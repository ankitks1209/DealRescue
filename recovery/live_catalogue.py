"""Reproducible, non-destructive loader for the genuine (is_synthetic=False)
cross-platform AMD AM4 + Intel LGA1700 PC hardware catalogue (Stage 7.5).

Provenance separation (mandatory):
- **Hardware specs, part numbers, BIOS prerequisites, physical clearances, and
  compatibility coverage:** Sourced directly from official OEM specifications
  (AMD, Intel, MSI, Western Digital, Corsair, DeepCool, LG) verified 2026-12-23.
- **Retail selling prices (net + 18% GST):** Derived from publicly observed
  Indian online retailer listings (MDComputers, Vedant Computers, PrimeABGB,
  Computech Store, Vishal Peripherals) observed 2026-12-23.
- **Retailer wholesale net costs, margin policy, and initial on-hand stock:**
  Explicitly **demonstration-only retailer assumptions** (~15% margin below
  retail net, 5 units per core SKU, 3 units monitor); NEVER represented as live
  retailer ERP cost or inventory data.

Non-destructive guarantee:
- Existing Product, Inventory, and CompatibilityConfiguration records are never
  overwritten or deleted. Synthetic fixtures remain untouched and quarantined
  under LIVE_MODE_ENABLED=True.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from .models import (
    CompatibilityConfiguration, ConfigStatus, ConfigurationItem, Inventory, Product, Role,
)
from .services import pricing, verification

GST_BPS = 1800
DEMO_COST_RATIO = Decimal("0.85")  # demonstration-only retailer wholesale cost assumption (15% gross margin)


def _net_from_observed_retail_inr(inr):
    """Derive exact integer net paise whose net + 18% line-level half-up GST
    matches the publicly observed GST-inclusive Indian retail price."""
    gross = int(inr) * 100
    est = int((Decimal(gross) * Decimal(10000) / Decimal(11800)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    for delta in (0, -1, 1, -2, 2):
        cand = est + delta
        if cand + pricing.line_tax(cand, GST_BPS) == gross:
            return cand
    return est


def _demo_wholesale_cost_paise(net_paise):
    return int((Decimal(net_paise) * DEMO_COST_RATIO).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


GENUINE_PRODUCTS = [
    {
        "sku": "CPU-R5-5600GT",
        "name": "AMD Ryzen 5 5600GT (AM4, 6C/12T, Radeon Vega 7, Wraith Stealth)",
        "role": Role.CPU,
        "family": "AM4-DDR4",
        "manufacturer": "AMD",
        "hardware_model": "Ryzen 5 5600GT",
        "part_number": "100-100001488BOX",
        "observed_retail_inr": 20500,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "socket": "AM4", "cores": 6, "threads": 12, "tdp_w": 65,
            "integrated_graphics": True, "cooler_included": True, "cooler_height_mm": 54,
            "price_source": "PrimeABGB/MDComputers India observed 2026-12-23 (INR 20,496-20,900)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "CPU-R5-5500GT",
        "name": "AMD Ryzen 5 5500GT (AM4, 6C/12T, Radeon Vega 7, Wraith Stealth)",
        "role": Role.CPU,
        "family": "AM4-DDR4",
        "manufacturer": "AMD",
        "hardware_model": "Ryzen 5 5500GT",
        "part_number": "100-100001489BOX",
        "observed_retail_inr": 15000,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "socket": "AM4", "cores": 6, "threads": 12, "tdp_w": 65,
            "integrated_graphics": True, "cooler_included": True, "cooler_height_mm": 54,
            "price_source": "MDComputers/Vedant India observed 2026-12-23 (INR 14,590-15,000)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "CPU-I5-12400",
        "name": "Intel Core i5-12400 (LGA1700, 6C/12T, UHD 730, Laminar RM1)",
        "role": Role.CPU,
        "family": "LGA1700-DDR4",
        "manufacturer": "Intel",
        "hardware_model": "Core i5-12400",
        "part_number": "BX8071512400",
        "observed_retail_inr": 14500,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "socket": "LGA1700", "cores": 6, "threads": 12, "tdp_w": 65, "max_turbo_w": 117,
            "integrated_graphics": True, "cooler_included": True, "cooler_height_mm": 47,
            "price_source": "Computech/IndiaMART India observed 2026-12-23 (INR 13,500-15,500)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "MB-B550M-VDHW",
        "name": "MSI B550M PRO-VDH WIFI (AM4, B550, mATX, DDR4, 2x M.2)",
        "role": Role.MOTHERBOARD,
        "family": "AM4-DDR4",
        "manufacturer": "MSI",
        "hardware_model": "B550M PRO-VDH WIFI",
        "part_number": "7C95-001R",
        "observed_retail_inr": 11000,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "socket": "AM4", "chipset": "B550", "form_factor": "mATX", "memory_type": "DDR4",
            "dimm_slots": 4, "m2_slots": 2, "flash_bios_button": True,
            "spec_url": "https://www.msi.com/Motherboard/B550M-PRO-VDH-WIFI",
            "price_source": "India retail observed 2026-12-23 (INR 10,500-12,000)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "MB-H610M-E-D4",
        "name": "MSI PRO H610M-E DDR4 (LGA1700, H610, mATX, DDR4, 1x M.2)",
        "role": Role.MOTHERBOARD,
        "family": "LGA1700-DDR4",
        "manufacturer": "MSI",
        "hardware_model": "PRO H610M-E DDR4",
        "part_number": "7D48-002R",
        "observed_retail_inr": 6600,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "socket": "LGA1700", "chipset": "H610", "form_factor": "mATX", "memory_type": "DDR4",
            "dimm_slots": 2, "m2_slots": 1,
            "spec_url": "https://www.msi.com/Motherboard/PRO-H610M-E-DDR4",
            "price_source": "Vedant/India retail observed 2026-12-23 (INR 6,300-7,000)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "RAM-LPX-16G-3200",
        "name": "Corsair Vengeance LPX 16GB (1x16GB) DDR4-3200 CL16",
        "role": Role.RAM,
        "family": "",
        "manufacturer": "Corsair",
        "hardware_model": "Vengeance LPX 16GB DDR4-3200",
        "part_number": "CMK16GX4M1E3200C16",
        "observed_retail_inr": 12100,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "memory_type": "DDR4", "capacity_gb": 16, "speed_mhz": 3200, "modules": 1,
            "price_source": "MDComputers/Vedant India observed 2026-12-23 (INR 12,055-13,300)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "RAM-LPX-8G-3200",
        "name": "Corsair Vengeance LPX 8GB (1x8GB) DDR4-3200 CL16",
        "role": Role.RAM,
        "family": "",
        "manufacturer": "Corsair",
        "hardware_model": "Vengeance LPX 8GB DDR4-3200",
        "part_number": "CMK8GX4M1E3200C16",
        "observed_retail_inr": 7540,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "memory_type": "DDR4", "capacity_gb": 8, "speed_mhz": 3200, "modules": 1,
            "price_source": "MDComputers/Vedant India observed 2026-12-23 (INR 7,530-7,720)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "SSD-SN580-1T",
        "name": "Western Digital WD Blue SN580 1TB M.2 2280 NVMe SSD",
        "role": Role.STORAGE,
        "family": "",
        "manufacturer": "Western Digital",
        "hardware_model": "WD Blue SN580 1TB",
        "part_number": "WDS100T3B0E",
        "observed_retail_inr": 6200,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "interface": "NVMe PCIe 4.0 x4", "form_factor": "M.2 2280", "capacity_gb": 1000,
            "price_source": "MDComputers India observed 2026-12-23 (INR 5,500-6,800)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "SSD-SN580-500G",
        "name": "Western Digital WD Blue SN580 500GB M.2 2280 NVMe SSD",
        "role": Role.STORAGE,
        "family": "",
        "manufacturer": "Western Digital",
        "hardware_model": "WD Blue SN580 500GB",
        "part_number": "WDS500G3B0E",
        "observed_retail_inr": 4000,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "interface": "NVMe PCIe 4.0 x4", "form_factor": "M.2 2280", "capacity_gb": 500,
            "price_source": "Vishal Peripherals/India observed 2026-12-23 (INR 3,500-4,500)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "PSU-A550BN-550W",
        "name": "MSI MAG A550BN 550W 80+ Bronze Power Supply",
        "role": Role.PSU,
        "family": "",
        "manufacturer": "MSI",
        "hardware_model": "MAG A550BN",
        "part_number": "306-7ZP2A11-CE0",
        "observed_retail_inr": 4200,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "wattage_w": 550, "efficiency": "80 PLUS Bronze", "length_mm": 140,
            "price_source": "India retail observed 2026-12-23 (INR 3,800-4,700)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "CASE-MATREXX40",
        "name": "DeepCool Matrexx 40 3FS Micro-ATX Cabinet",
        "role": Role.CASE,
        "family": "",
        "manufacturer": "DeepCool",
        "hardware_model": "Matrexx 40 3FS",
        "part_number": "DP-MATX-MATREXX40-3FS",
        "observed_retail_inr": 3500,
        "demo_stock": 5,
        "is_optional": False,
        "attributes": {
            "form_factor": "mATX", "max_cooler_mm": 165, "max_psu_mm": 160, "max_gpu_mm": 320,
            "price_source": "MDComputers/India observed 2026-12-23 (INR 2,999-3,699)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
    {
        "sku": "MON-LG-24MR400B",
        "name": "LG 24MR400-B 23.8-inch Full HD IPS 100Hz Monitor",
        "role": Role.MONITOR,
        "family": "",
        "manufacturer": "LG",
        "hardware_model": "24MR400-B",
        "part_number": "24MR400-B.ATR",
        "observed_retail_inr": 7500,
        "demo_stock": 3,
        "is_optional": True,
        "attributes": {
            "size_inch": 23.8, "panel": "IPS", "resolution": "1920x1080", "refresh_hz": 100,
            "inputs": ["HDMI", "VGA"],
            "price_source": "MDComputers/Computech India observed 2026-12-23 (INR 6,900-8,000)",
            "commercial_note": "wholesale cost and stock are demonstration-only assumptions",
        },
    },
]


def _am4_coverage(cpu_model, cpu_pn, ram_label, ssd_label):
    return {
        "bios": {
            "status": "evidence",
            "detail": (
                f"MSI B550M PRO-VDH WIFI (7C95-001R, https://www.msi.com/Motherboard/B550M-PRO-VDH-WIFI) "
                f"supports AMD {cpu_model} ({cpu_pn}) from BIOS 7C95v2J / 7C95v2K (AGESA ComboAm4v2PI 1.2.0.C+); "
                f"board includes USB Flash BIOS Button for CPU-less update if older stock BIOS is installed."
            ),
        },
        "memory": {
            "status": "evidence",
            "detail": (
                f"MSI B550M PRO-VDH WIFI provides 4x DDR4 UDIMM slots supporting JEDEC 1866-3200 MHz (up to 128 GB); "
                f"{ram_label} is non-ECC unbuffered DDR4-3200 matching JEDEC/A-XMP board spec."
            ),
        },
        "storage": {
            "status": "evidence",
            "detail": (
                f"MSI B550M PRO-VDH WIFI M2_1 slot (Key M, 2242/2260/2280, PCIe 3.0 x4 on Cezanne APU) with "
                f"M.2 Shield Frozr accepts {ssd_label} (M.2 2280 PCIe Gen4 x4, backward-compatible at PCIe 3.0 x4)."
            ),
        },
        "physical": {
            "status": "evidence",
            "detail": (
                "DeepCool Matrexx 40 3FS (DP-MATX-MATREXX40-3FS) supports mATX motherboards, max CPU cooler 165 mm "
                "(AMD Wraith Stealth is 54 mm), and max PSU length 160 mm (MSI MAG A550BN is 140 mm)."
            ),
        },
        "thermal": {
            "status": "evidence",
            "detail": (
                f"AMD {cpu_model} 65W default TDP paired with bundled 65W-rated AMD Wraith Stealth cooler (54 mm) "
                f"inside 3-fan mesh-front DeepCool Matrexx 40 3FS cabinet."
            ),
        },
        "power": {
            "status": "evidence",
            "detail": (
                "MSI MAG A550BN (306-7ZP2A11-CE0, 550W 80+ Bronze, DC-to-DC, OVP/OCP/OPP/OTP/SCP) provides >3x "
                "headroom for 65W iGPU build (~110-140W peak system draw)."
            ),
        },
        "graphics": {
            "status": "evidence",
            "detail": (
                f"AMD {cpu_model} includes integrated Radeon Vega 7 graphics routed through MSI B550M PRO-VDH WIFI "
                f"HDMI/DisplayPort/VGA outputs; no discrete GPU required."
            ),
        },
    }


def _lga1700_coverage(ram_label, ssd_label):
    return {
        "bios": {
            "status": "evidence",
            "detail": (
                "MSI PRO H610M-E DDR4 (7D48-002R, https://www.msi.com/Motherboard/PRO-H610M-E-DDR4) natively "
                "supports 12th Gen Intel Core i5-12400 (BX8071512400) from initial production BIOS 7D48vA0 (Jul 2022)."
            ),
        },
        "memory": {
            "status": "evidence",
            "detail": (
                f"MSI PRO H610M-E DDR4 provides 2x DDR4 UDIMM slots supporting up to DDR4-3200 MHz (64 GB max); "
                f"{ram_label} is non-ECC unbuffered DDR4-3200 matching board JEDEC/POR spec."
            ),
        },
        "storage": {
            "status": "evidence",
            "detail": (
                f"MSI PRO H610M-E DDR4 provides 1x M.2 Key M slot (2242/2260/2280, PCIe 3.0 x4 from H610); "
                f"{ssd_label} (M.2 2280 NVMe PCIe Gen4 x4) operates backward-compatibly at PCIe 3.0 x4."
            ),
        },
        "physical": {
            "status": "evidence",
            "detail": (
                "DeepCool Matrexx 40 3FS (DP-MATX-MATREXX40-3FS) supports mATX motherboards, max CPU cooler 165 mm "
                "(Intel Laminar RM1 is 47 mm), and max PSU length 160 mm (MSI MAG A550BN is 140 mm)."
            ),
        },
        "thermal": {
            "status": "evidence",
            "detail": (
                "Intel Core i5-12400 (65W base / 117W max turbo) paired with bundled Intel Laminar RM1 cooler "
                "(47 mm, rated for 65W 12th Gen Core) inside 3-fan mesh-front DeepCool Matrexx 40 3FS cabinet."
            ),
        },
        "power": {
            "status": "evidence",
            "detail": (
                "MSI MAG A550BN (306-7ZP2A11-CE0, 550W 80+ Bronze, DC-to-DC, OVP/OCP/OPP/OTP/SCP) provides >3x "
                "headroom for i5-12400 iGPU build (~120-150W peak system draw)."
            ),
        },
        "graphics": {
            "status": "evidence",
            "detail": (
                "Intel Core i5-12400 includes integrated Intel UHD Graphics 730 routed through MSI PRO H610M-E DDR4 "
                "HDMI 1.4 and VGA outputs; no discrete GPU required."
            ),
        },
    }


GENUINE_CONFIGURATIONS = [
    {
        "label": "AMD Ryzen 5 5600GT + MSI B550M PRO-VDH WIFI (16GB / 1TB)",
        "family": "AM4-DDR4",
        "skus": ["CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200", "SSD-SN580-1T", "PSU-A550BN-550W", "CASE-MATREXX40"],
        "evidence_reference": "OEM-AM4-B550M-5600GT-16G-1T-20261223",
        "coverage": _am4_coverage("Ryzen 5 5600GT", "100-100001488BOX", "Corsair CMK16GX4M1E3200C16 16GB", "WD Blue SN580 1TB (WDS100T3B0E)"),
    },
    {
        "label": "AMD Ryzen 5 5600GT + MSI B550M PRO-VDH WIFI (16GB / 500GB)",
        "family": "AM4-DDR4",
        "skus": ["CPU-R5-5600GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200", "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40"],
        "evidence_reference": "OEM-AM4-B550M-5600GT-16G-500G-20261223",
        "coverage": _am4_coverage("Ryzen 5 5600GT", "100-100001488BOX", "Corsair CMK16GX4M1E3200C16 16GB", "WD Blue SN580 500GB (WDS500G3B0E)"),
    },
    {
        "label": "AMD Ryzen 5 5500GT + MSI B550M PRO-VDH WIFI (16GB / 500GB)",
        "family": "AM4-DDR4",
        "skus": ["CPU-R5-5500GT", "MB-B550M-VDHW", "RAM-LPX-16G-3200", "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40"],
        "evidence_reference": "OEM-AM4-B550M-5500GT-16G-500G-20261223",
        "coverage": _am4_coverage("Ryzen 5 5500GT", "100-100001489BOX", "Corsair CMK16GX4M1E3200C16 16GB", "WD Blue SN580 500GB (WDS500G3B0E)"),
    },
    {
        "label": "AMD Ryzen 5 5500GT + MSI B550M PRO-VDH WIFI (8GB / 500GB)",
        "family": "AM4-DDR4",
        "skus": ["CPU-R5-5500GT", "MB-B550M-VDHW", "RAM-LPX-8G-3200", "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40"],
        "evidence_reference": "OEM-AM4-B550M-5500GT-8G-500G-20261223",
        "coverage": _am4_coverage("Ryzen 5 5500GT", "100-100001489BOX", "Corsair CMK8GX4M1E3200C16 8GB", "WD Blue SN580 500GB (WDS500G3B0E)"),
    },
    {
        "label": "Intel Core i5-12400 + MSI PRO H610M-E DDR4 (16GB / 500GB)",
        "family": "LGA1700-DDR4",
        "skus": ["CPU-I5-12400", "MB-H610M-E-D4", "RAM-LPX-16G-3200", "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40"],
        "evidence_reference": "OEM-LGA1700-H610ME-12400-16G-500G-20261223",
        "coverage": _lga1700_coverage("Corsair CMK16GX4M1E3200C16 16GB", "WD Blue SN580 500GB (WDS500G3B0E)"),
    },
    {
        "label": "Intel Core i5-12400 + MSI PRO H610M-E DDR4 (8GB / 500GB)",
        "family": "LGA1700-DDR4",
        "skus": ["CPU-I5-12400", "MB-H610M-E-D4", "RAM-LPX-8G-3200", "SSD-SN580-500G", "PSU-A550BN-550W", "CASE-MATREXX40"],
        "evidence_reference": "OEM-LGA1700-H610ME-12400-8G-500G-20261223",
        "coverage": _lga1700_coverage("Corsair CMK8GX4M1E3200C16 8GB", "WD Blue SN580 500GB (WDS500G3B0E)"),
    },
]


def preview_genuine_catalogue():
    """Return calculated GST-inclusive retail totals and provenance summary without DB writes."""
    by_sku = {}
    rows = []
    for spec in GENUINE_PRODUCTS:
        net = _net_from_observed_retail_inr(spec["observed_retail_inr"])
        tax = pricing.line_tax(net, GST_BPS)
        cost = _demo_wholesale_cost_paise(net)
        gross = net + tax
        by_sku[spec["sku"]] = {"net": net, "tax": tax, "gross": gross, "cost": cost}
        rows.append({
            "sku": spec["sku"],
            "manufacturer": spec["manufacturer"],
            "model": spec["hardware_model"],
            "part_number": spec["part_number"],
            "net_paise": net,
            "tax_bps": GST_BPS,
            "payable_paise": gross,
            "demo_cost_paise": cost,
            "demo_stock": spec["demo_stock"],
        })
    builds = []
    for cfg in GENUINE_CONFIGURATIONS:
        total = sum(by_sku[s]["gross"] for s in cfg["skus"])
        builds.append({
            "label": cfg["label"],
            "family": cfg["family"],
            "evidence_reference": cfg["evidence_reference"],
            "merchandise_payable_paise": total,
        })
    return {"products": rows, "configurations": builds}


def load_genuine_catalogue(*, verified_by="retailer-tech-lead", now=None):
    """Idempotently and non-destructively load the genuine (is_synthetic=False)
    cross-platform AMD + Intel hardware catalogue and OEM-verified configurations.
    Never overwrites existing Product, Inventory, or verified Configuration rows."""
    if not (verified_by or "").strip():
        raise ValueError("verified_by must be a non-empty real verifier identifier")
    verified_at = now or timezone.now()
    summary = {
        "products_created": 0,
        "products_existing": 0,
        "inventory_created": 0,
        "configs_created": 0,
        "configs_verified": 0,
        "configs_existing": 0,
    }
    created_cfg_specs = []
    with transaction.atomic():
        products = {}
        for spec in GENUINE_PRODUCTS:
            net = _net_from_observed_retail_inr(spec["observed_retail_inr"])
            cost = _demo_wholesale_cost_paise(net)
            prod, created = Product.objects.get_or_create(
                sku=spec["sku"],
                defaults={
                    "name": spec["name"],
                    "role": spec["role"],
                    "family": spec["family"],
                    "attributes": spec["attributes"],
                    "is_synthetic": False,
                    "manufacturer": spec["manufacturer"],
                    "hardware_model": spec["hardware_model"],
                    "part_number": spec["part_number"],
                    "is_optional": spec["is_optional"],
                    "active": True,
                    "delivery_eligible": True,
                    "net_unit_price_paise": net,
                    "tax_bps": GST_BPS,
                    "net_unit_cost_paise": cost,
                },
            )
            products[spec["sku"]] = prod
            if created:
                summary["products_created"] += 1
            else:
                summary["products_existing"] += 1
            _inv, inv_created = Inventory.objects.get_or_create(
                product=prod,
                defaults={"on_hand": spec["demo_stock"], "reserved": 0},
            )
            if inv_created:
                summary["inventory_created"] += 1

        for cfg_spec in GENUINE_CONFIGURATIONS:
            key = CompatibilityConfiguration.build_canonical_key([(s, 1) for s in cfg_spec["skus"]])
            cfg = CompatibilityConfiguration.objects.filter(canonical_key=key).first()
            if cfg is not None:
                summary["configs_existing"] += 1
                continue
            cfg = CompatibilityConfiguration.objects.create(
                canonical_key=key,
                label=cfg_spec["label"],
                family=cfg_spec["family"],
                status=ConfigStatus.UNVERIFIED,
            )
            summary["configs_created"] += 1
            for sku in cfg_spec["skus"]:
                ConfigurationItem.objects.create(configuration=cfg, product=products[sku], quantity=1)
            created_cfg_specs.append((cfg, cfg_spec))

        for cfg, cfg_spec in created_cfg_specs:
            verification.verify_configuration(
                cfg.pk,
                expected_previous_revision=None,
                expected_previous_status=ConfigStatus.UNVERIFIED,
                evidence_reference=cfg_spec["evidence_reference"],
                evidence_revision=1,
                verified_by=verified_by,
                coverage=cfg_spec["coverage"],
                verified_component_fingerprint=cfg.current_component_fingerprint(),
                verified_at=verified_at,
                source="staff",
            )
            summary["configs_verified"] += 1
    return summary
